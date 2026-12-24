# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Preconfigured skills resolve their template categories against the platform category table (EPMCDME-19224).

A template id resolves by id, else by its default name (an admin may have recreated a category under another
id), else the default row is inserted, else the skill gets Other. Gated on TEST_LOCAL_PG_URL (pytest.ini pins
PG_URL to a dead port). Each test works in its own schema.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel

from codemie.clients import postgres
from codemie.rest_api.models.category import Category
from external.deployment_scripts.preconfigured_skills import _resolve_template_categories

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")


def _engine_url() -> str:
    return _URL.replace("postgresql://", "postgresql+psycopg2://", 1)


@pytest.fixture
def engine(monkeypatch):
    schema = f"skillcat19224_{uuid.uuid4().hex[:12]}"
    admin = create_engine(_engine_url())
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(_engine_url(), connect_args={"options": f"-csearch_path={schema},public"})
    try:
        try:
            SQLModel.metadata.create_all(engine, tables=[Category.__table__])
        except IntegrityError:
            SQLModel.metadata.create_all(engine, tables=[Category.__table__])
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def add_categories(engine, *rows: tuple[str, str]) -> None:
    now = datetime.now(UTC)
    with Session(engine) as session:
        for category_id, name in rows:
            session.add(Category(id=category_id, name=name, description="", date=now, update_date=now))
        session.commit()


def stored(engine) -> dict[str, str]:
    with engine.connect() as conn:
        return {row[0]: row[1] for row in conn.execute(text("SELECT id, name FROM categories"))}


def test_template_ids_on_the_platform_list_are_kept_in_order(engine):
    add_categories(engine, ("engineering", "Engineering"), ("project-management", "Project Management"))

    assert _resolve_template_categories(["project-management", "engineering"]) == ["project-management", "engineering"]
    assert len(stored(engine)) == 2


def test_a_category_recreated_under_a_uuid_is_found_by_name(engine):
    add_categories(engine, ("engineering", "Engineering"), ("5d3f9a52-uuid", "Talent Acquisition"))

    assert _resolve_template_categories(["talent-acquisition", "engineering"]) == ["5d3f9a52-uuid", "engineering"]
    assert "talent-acquisition" not in stored(engine)


def test_a_deleted_category_is_inserted_with_its_default_id_and_name(engine):
    add_categories(engine, ("engineering", "Engineering"))

    assert _resolve_template_categories(["knowledge-management", "engineering"]) == [
        "knowledge-management",
        "engineering",
    ]
    assert stored(engine)["knowledge-management"] == "Knowledge Management"


def test_talent_acquisition_and_other_have_default_rows_too(engine):
    add_categories(engine, ("engineering", "Engineering"))

    assert _resolve_template_categories(["talent-acquisition", "other"]) == ["talent-acquisition", "other"]
    assert stored(engine)["talent-acquisition"] == "Talent Acquisition"
    assert stored(engine)["other"] == "Other"


def test_an_unknown_id_becomes_other_and_other_is_reused_by_name(engine):
    add_categories(engine, ("engineering", "Engineering"), ("uuid-other", "Other"))

    assert _resolve_template_categories(["system_design", "engineering"]) == ["uuid-other", "engineering"]
    assert "other" not in stored(engine)


def test_a_duplicate_after_resolution_is_stored_once(engine):
    add_categories(engine, ("engineering", "Engineering"), ("uuid-other", "Other"))

    assert _resolve_template_categories(["old_one", "engineering", "old_two", "other"]) == [
        "uuid-other",
        "engineering",
    ]


def test_an_empty_platform_list_returns_none_and_inserts_nothing(engine):
    assert _resolve_template_categories(["engineering"]) is None
    assert stored(engine) == {}


def test_an_unreadable_platform_list_returns_none(monkeypatch):
    def broken(cls):
        raise RuntimeError("database is down")

    monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(broken))

    assert _resolve_template_categories(["engineering"]) is None


def test_running_it_twice_changes_nothing(engine):
    add_categories(engine, ("engineering", "Engineering"))
    first = _resolve_template_categories(["knowledge-management", "system_design"])

    before = stored(engine)
    second = _resolve_template_categories(["knowledge-management", "system_design"])

    assert first == second == ["knowledge-management", "other"]
    assert stored(engine) == before
