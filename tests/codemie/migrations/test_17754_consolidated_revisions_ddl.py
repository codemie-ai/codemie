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

"""The DDL the EPMCDME-17754 consolidated revisions emit, pinned to the SQLModel tables without a database.

``upgrade()`` runs against a recording stand-in for ``alembic.op``; the recorded ``create_table`` and ``create_index``
calls are rebuilt into SQLAlchemy tables and compared with the model tables on columns, types, nullability, server
defaults, foreign keys, CHECK constraints, unique constraints and index predicates. Runs under ``make test``.
"""

from __future__ import annotations

import importlib
import re
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from codemie.rest_api.models import codeminions as models
from codemie.rest_api.models.integration_gateway_audit import IntegrationGatewayAudit
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.service.codeminions.quota.policy import COMPUTE_STATES

GATEWAY_AUDIT = "external.alembic.versions.3f7a91c2d4e8_integration_gateway_audit"
CODEMINIONS_SCHEMA = "external.alembic.versions.8b1d5e6f2a90_codeminions_schema"
DIALECT = postgresql.dialect()

CODEMINIONS_MODELS = [
    models.CodeMinionsSession,
    models.CodeMinionsSessionSnapshot,
    models.CodeMinionsBinding,
    models.CodeMinionsSessionEvent,
    models.CodeMinionsChannelPosition,
    models.CodeMinionsOwnerLease,
    models.CodeMinionsOutboxMessage,
    models.CodeMinionsEventCounter,
    models.CodeMinionsProject,
    models.CodeMinionsTurnEnd,
]

# Columns that a revision added after the consolidated baseline, so the baseline DDL cannot carry them.
# Each is exempt from the table comparison only, and only on the table it belongs to.
LATER_REVISION_COLUMNS = {
    # Added by revision a9c4e7b2d5f1 (EPMCDME-18557), after the consolidated baseline 8b1d5e6f2a90.
    "codeminions_bindings": {"supports_files", "start_id", "mirrored_start_id"},
    # ... and by revision c7d1f3a5b9e2 (EPMCDME-19144), d4f1a8c6b329 (EPMCDME-19131), e19280a1b2c3 (EPMCDME-19280).
    "codeminions_sessions": {
        "reset_epoch",
        "reset_seq",
        "reset_owed",
        "size",
        "usage_cursor",
        "stop_requested_at",
        "limit_scope",
    },
    # Added by revision e19280a1b2c3 (EPMCDME-19280): background jobs and monitors.
    "codeminions_channel_positions": {"background_overflow_at"},
}

# Indexes added or whose partial-index predicates were widened by later revisions after baseline 8b1d5e6f2a90.
LATER_REVISION_INDEXES = {
    # Added by revision e19280a1b2c3 (EPMCDME-19280).
    "uq_codeminions_events_background_delivery",
    "ix_codeminions_events_background_task_event",
}
BASELINE_INDEX_PREDICATES = {
    # Widened by revision e19280a1b2c3 (EPMCDME-19280); these are the predicates created in 8b1d5e6f2a90.
    "ix_codeminions_session_events_activity_kinds": (
        "kind IN ('user.message', 'user.answer', 'agent.turn_end', 'agent.question', "
        "'approval.requested', 'approval.decided')"
    ),
    "ix_codeminions_session_events_opener_kinds": (
        "kind IN ('user.message', 'user.answer', 'approval.decided', 'agent.turn_end', 'session.stopped', "
        "'message.refused', 'session.status')"
    ),
    "ix_codeminions_session_events_turn_kinds": "kind IN ('agent.turn_end', 'session.stopped', 'setup.done')",
}


class RecordedDdl:
    """What ``upgrade()`` asked ``op`` to create: tables rebuilt from ``create_table`` and the ``create_index`` calls."""

    def __init__(self) -> None:
        self.metadata = sa.MetaData()
        self.indexes: dict[str, tuple[str, tuple[Any, ...], bool, str]] = {}
        self.foreign_keys: list[tuple[str, str, str]] = []

    def create_table(self, name: str, *elements: Any, **kwargs: Any) -> sa.Table:
        return sa.Table(name, self.metadata, *elements, **kwargs)

    def create_index(self, name: str, table: str, columns: list[Any], unique: bool = False, **kwargs: Any) -> None:
        where = kwargs.get("postgresql_where")
        self.indexes[name] = (table, tuple(str(c) for c in columns), unique, "" if where is None else str(where))

    def create_foreign_key(self, name: str, source: str, target: str, *_: Any, **__: Any) -> None:
        self.foreign_keys.append((name, source, target))


def record_upgrade(module_name: str, monkeypatch: pytest.MonkeyPatch) -> RecordedDdl:
    module: ModuleType = importlib.import_module(module_name)
    recorded = RecordedDdl()
    stand_in = MagicMock()
    stand_in.create_table.side_effect = recorded.create_table
    stand_in.create_index.side_effect = recorded.create_index
    stand_in.create_foreign_key.side_effect = recorded.create_foreign_key
    monkeypatch.setattr(module, "op", stand_in)
    module.upgrade()
    return recorded


def column_shape(column: sa.Column) -> tuple[str, bool, bool, str | None]:
    default = column.server_default
    default_sql = None if default is None else str(getattr(default.arg, "text", default.arg))
    return (column.type.compile(dialect=DIALECT), column.nullable, column.primary_key, default_sql)


def table_shape(table: sa.Table) -> dict[str, Any]:
    return {
        "columns": {c.name: column_shape(c) for c in table.columns},
        "foreign_keys": {
            (tuple(fk.parent.name for fk in c.elements), tuple(fk.target_fullname for fk in c.elements), c.ondelete)
            for c in table.constraints
            if isinstance(c, sa.ForeignKeyConstraint)
        },
        "checks": {c.name: str(c.sqltext) for c in table.constraints if isinstance(c, sa.CheckConstraint)},
        "uniques": {tuple(c.name for c in u.columns) for u in table.constraints if isinstance(u, sa.UniqueConstraint)},
    }


def model_indexes(table: sa.Table) -> dict[str, tuple[str, tuple[Any, ...], bool, str]]:
    shapes = {}
    for index in table.indexes:
        where = index.dialect_options["postgresql"]["where"]
        columns = tuple(str(e) if isinstance(e, sa.sql.elements.TextClause) else e.name for e in index.expressions)
        shapes[index.name] = (table.name, columns, bool(index.unique), "" if where is None else str(where))
    return shapes


@pytest.fixture
def codeminions_ddl(monkeypatch: pytest.MonkeyPatch) -> RecordedDdl:
    return record_upgrade(CODEMINIONS_SCHEMA, monkeypatch)


@pytest.mark.parametrize("model", CODEMINIONS_MODELS, ids=lambda m: m.__tablename__)
def test_codeminions_table_matches_model(codeminions_ddl: RecordedDdl, model: type) -> None:
    created = codeminions_ddl.metadata.tables[model.__tablename__]
    expected = model.__table__

    migrated, modelled = table_shape(created), table_shape(expected)
    later = LATER_REVISION_COLUMNS.get(model.__tablename__, set())

    assert migrated["columns"] == {name: shape for name, shape in modelled["columns"].items() if name not in later}
    assert migrated["checks"] == modelled["checks"]
    assert migrated["uniques"] == modelled["uniques"]
    # The session -> snapshot marker FK is added by create_foreign_key, after both tables exist.
    marker = {(("snapshot_in_progress",), ("codeminions_session_snapshots.id",), "SET NULL")}
    assert (
        migrated["foreign_keys"] | (marker if model is models.CodeMinionsSession else set()) == modelled["foreign_keys"]
    )


def test_later_revision_columns_exist_only_on_their_model() -> None:
    for table_name, columns in LATER_REVISION_COLUMNS.items():
        holders = {m.__tablename__ for m in CODEMINIONS_MODELS if columns & set(m.__table__.columns.keys())}
        assert holders == {table_name}


def test_codeminions_creates_exactly_the_model_tables(codeminions_ddl: RecordedDdl) -> None:
    assert set(codeminions_ddl.metadata.tables) == {m.__tablename__ for m in CODEMINIONS_MODELS}


def test_codeminions_indexes_match_models(codeminions_ddl: RecordedDdl) -> None:
    expected: dict[str, tuple[str, tuple[Any, ...], bool, str]] = {}
    for model in CODEMINIONS_MODELS:
        for name, shape in model_indexes(model.__table__).items():
            if name in LATER_REVISION_INDEXES:
                continue
            if name in BASELINE_INDEX_PREDICATES:
                table, columns, unique, _ = shape
                shape = (table, columns, unique, BASELINE_INDEX_PREDICATES[name])
            expected[name] = shape

    assert codeminions_ddl.indexes == expected


def test_codeminions_migrated_schema_has_the_agent_state_index(codeminions_ddl: RecordedDdl) -> None:
    table, columns, unique, where = codeminions_ddl.indexes["ix_codeminions_session_events_agent_state"]

    assert (table, columns, unique) == ("codeminions_session_events", ("session_id", "ordinal"), False)
    assert where == "kind = 'agent.state'"


def test_codeminions_migrated_channel_positions_carry_the_nullable_retire_mark(codeminions_ddl: RecordedDdl) -> None:
    columns = codeminions_ddl.metadata.tables["codeminions_channel_positions"].c

    assert isinstance(columns.retired_generation.type, sa.Integer) and columns.retired_generation.nullable
    assert isinstance(columns.retired_seq.type, sa.BigInteger) and columns.retired_seq.nullable


def test_codeminions_marker_foreign_key_is_added_between_the_two_tables(codeminions_ddl: RecordedDdl) -> None:
    assert codeminions_ddl.foreign_keys == [
        (models.SNAPSHOT_MARKER_FOREIGN_KEY_NAME, models.SESSIONS_TABLE, models.SNAPSHOTS_TABLE)
    ]


def test_gateway_audit_table_matches_model(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = record_upgrade(GATEWAY_AUDIT, monkeypatch)
    expected = IntegrationGatewayAudit.__table__

    assert set(recorded.metadata.tables) == {expected.name}
    assert table_shape(recorded.metadata.tables[expected.name]) == table_shape(expected)
    assert recorded.indexes == model_indexes(expected) | {
        "ix_integration_gateway_audit_time": (expected.name, ("time",), False, "")
    }


COMPUTE_LIMITS = "external.alembic.versions.d4f1a8c6b329_codeminions_compute_limits"


def record_compute_limits(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    module = importlib.import_module(COMPUTE_LIMITS)
    stand_in = MagicMock()
    monkeypatch.setattr(module, "op", stand_in)
    module.upgrade()
    return stand_in


def test_compute_limits_keeps_the_size_server_default_for_old_replicas(monkeypatch: pytest.MonkeyPatch) -> None:
    op = record_compute_limits(monkeypatch)

    added = {c.args[1].name: c.args[1] for c in op.add_column.call_args_list if c.args[0] == "codeminions_sessions"}
    assert added["size"].server_default.arg == "standard"
    assert not any(c.args[:2] == ("codeminions_sessions", "size") for c in op.alter_column.call_args_list)
    assert models.CodeMinionsSession.__table__.c.size.server_default.arg == "standard"


def test_compute_limits_insert_without_size_yields_standard(monkeypatch: pytest.MonkeyPatch) -> None:
    op = record_compute_limits(monkeypatch)
    engine = sa.create_engine("sqlite://")
    table = sa.Table("codeminions_sessions", sa.MetaData(), sa.Column("id", sa.String(), primary_key=True))
    for call in op.add_column.call_args_list:
        column = call.args[1]
        table.append_column(column.copy())
    with engine.begin() as connection:
        table.create(connection)
        connection.execute(sa.text("INSERT INTO codeminions_sessions (id) VALUES ('s1')"))
        assert connection.execute(sa.text("SELECT size FROM codeminions_sessions")).scalar_one() == "standard"


def test_compute_limits_pending_answers_carry_nullable_file_names(monkeypatch: pytest.MonkeyPatch) -> None:
    op = record_compute_limits(monkeypatch)

    created = {c.args[0]: c.args[1:] for c in op.create_table.call_args_list}
    columns = {e.name: e for e in created["codeminions_pending_answers"] if isinstance(e, sa.Column)}
    assert columns["file_names"].nullable is True
    assert CodeMinionsPendingAnswer.__table__.c.file_names.nullable is True


def test_compute_limits_backfill_uses_the_compute_states_only(monkeypatch: pytest.MonkeyPatch) -> None:
    op = record_compute_limits(monkeypatch)

    statements = [str(c.args[0]) for c in op.execute.call_args_list]
    backfill = next(s for s in statements if "usage_cursor" in s)
    assert sorted(re.findall(r"'(\w+)'", backfill)) == sorted(s.value for s in COMPUTE_STATES)
    assert "codeminions_bindings" not in backfill
