# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.


"""Checks for revision 5b8e3a7c9d14, which adds the workflow recovery candidates partial index."""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from types import ModuleType
from unittest import mock

import pytest
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

ALEMBIC_DIR = Path(__file__).resolve().parents[3] / "src" / "external" / "alembic"
REVISION_ID = "5b8e3a7c9d14"
INDEX_NAME = "ix_workflow_executions_recovery_candidates"
PREDICATE = (
    "parent_execution_id IS NULL AND recovery_generation IS NOT NULL AND overall_status IN ('IN_PROGRESS','RECOVERING')"
)


def _revision_module() -> ModuleType:
    return ScriptDirectory(str(ALEMBIC_DIR)).get_revision(REVISION_ID).module


def test_revision_follows_recovery_generation():
    module = _revision_module()

    assert module.revision == REVISION_ID
    assert module.down_revision == "c7d2e9a4b1f6"


def test_upgrade_creates_partial_index_concurrently_in_autocommit_block():
    op = mock.MagicMock()
    module = _revision_module()
    with mock.patch.object(module, "op", op):
        module.upgrade()

    op.get_context.return_value.autocommit_block.assert_called_once_with()
    op.get_context.return_value.autocommit_block.return_value.__enter__.assert_called_once()
    op.create_index.assert_called_once()
    args = op.create_index.call_args.args
    kwargs = op.create_index.call_args.kwargs
    assert args == (INDEX_NAME, "workflow_executions", ["overall_status"])
    assert kwargs["postgresql_concurrently"] is True
    assert kwargs["if_not_exists"] is True
    assert str(kwargs["postgresql_where"]) == PREDICATE
    assert not op.execute.called


def test_downgrade_drops_index_concurrently_in_autocommit_block():
    op = mock.MagicMock()
    module = _revision_module()
    with mock.patch.object(module, "op", op):
        module.downgrade()

    op.get_context.return_value.autocommit_block.assert_called_once_with()
    op.drop_index.assert_called_once_with(
        INDEX_NAME,
        table_name="workflow_executions",
        postgresql_concurrently=True,
        if_exists=True,
    )
    assert not op.execute.called


@pytest.fixture
def pg_scratch_schema():
    url = os.environ.get("TEST_LOCAL_PG_URL")
    if not url:
        pytest.skip("TEST_LOCAL_PG_URL is not set")
    schema = f"mig_{uuid.uuid4().hex[:10]}"
    admin = sa.create_engine(url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        conn.execute(
            sa.text(
                f'CREATE TABLE "{schema}".workflow_executions (id varchar PRIMARY KEY, overall_status varchar, '
                "parent_execution_id varchar, recovery_generation integer)"
            )
        )
    engine = sa.create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        yield engine, schema
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _index_definitions(conn, schema: str) -> list[str]:
    return list(
        conn.execute(
            sa.text("SELECT indexdef FROM pg_indexes WHERE schemaname = :s AND indexname = :i"),
            {"s": schema, "i": INDEX_NAME},
        ).scalars()
    )


def test_upgrade_and_downgrade_are_idempotent_on_postgres(pg_scratch_schema):
    engine, schema = pg_scratch_schema
    module = _revision_module()
    with engine.connect() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context), mock.patch.object(module, "op", Operations(context)):
            with context.begin_transaction():
                module.upgrade()
                module.upgrade()
            definitions = _index_definitions(conn, schema)
            assert len(definitions) == 1
            assert "WHERE" in definitions[0] and "RECOVERING" in definitions[0]

            with context.begin_transaction():
                module.downgrade()
                module.downgrade()
            assert _index_definitions(conn, schema) == []
