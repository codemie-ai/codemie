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

"""Alembic revision that moves skill categories from the old enum values to platform category ids (EPMCDME-19224).

The revision functions run on a real Postgres connection, in a fresh schema per test that holds the minimal
pre-change state (the `categories` and `skills` columns the revision reads or writes). Gated on TEST_LOCAL_PG_URL
(pytest.ini pins PG_URL to a dead port).
"""

from __future__ import annotations

import importlib.util
import json
import os
import uuid

import pytest
import yaml
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

ALEMBIC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "external", "alembic"))
VERSIONS_DIR = os.path.join(ALEMBIC_DIR, "versions")
SEED_FILE = os.path.join(ALEMBIC_DIR, "..", "..", "..", "config", "categories", "assistant-categories.yaml")
MIGRATION_REVISION = "d3f6b8a2c150"
MIGRATION_FILENAME = f"{MIGRATION_REVISION}_skills_use_platform_categories.py"

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
_needs_pg = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

# Every value of the removed skill category enum
OLD_VALUES = [
    "development",
    "engineering",
    "testing",
    "quality_assurance",
    "code_review",
    "documentation",
    "devops",
    "security",
    "compliance",
    "monitoring_alerts",
    "architecture",
    "ui_ux_design",
    "data_analysis",
    "data_analytics",
    "project_management",
    "product_management",
    "business_analysis",
    "migration_modernization",
    "support",
    "customer_experience",
    "knowledge_management",
    "training",
    "presales",
    "interview",
    "talent_acquisition",
    "other",
]

_PRE_STATE = """
CREATE TABLE categories (
    id VARCHAR PRIMARY KEY,
    date TIMESTAMP,
    update_date TIMESTAMP,
    name VARCHAR NOT NULL,
    description VARCHAR
);
CREATE UNIQUE INDEX ix_categories_name ON categories (name);
CREATE TABLE skills (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, categories JSONB);
"""


def _load_migration():
    path = os.path.join(VERSIONS_DIR, MIGRATION_FILENAME)
    spec = importlib.util.spec_from_file_location("test_skill_categories_migration_module", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def migration():
    return _load_migration()


@pytest.fixture
def engine():
    schema = f"skillcatmig19224_{uuid.uuid4().hex[:12]}"
    url = _URL.replace("postgresql://", "postgresql+psycopg2://", 1)
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
    try:
        with engine.begin() as conn:
            conn.execute(text(_PRE_STATE))
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def _run(engine, fn):
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            return fn()


def _category(engine, category_id: str, name: str) -> None:
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO categories (id, name, description, date, update_date) VALUES (:i, :n, '', now(), now())"),
            {"i": category_id, "n": name},
        )


def _skill(engine, skill_id: str, categories) -> None:
    """``categories`` is stored as given: a list, a scalar, None (JSON null), or the string "SQL NULL"."""
    with engine.begin() as conn:
        if categories == "SQL NULL":
            conn.execute(text("INSERT INTO skills (id, name, categories) VALUES (:i, :i, NULL)"), {"i": skill_id})
        else:
            conn.execute(
                text("INSERT INTO skills (id, name, categories) VALUES (:i, :i, CAST(:c AS jsonb))"),
                {"i": skill_id, "c": json.dumps(categories)},
            )


def _skills(engine) -> dict:
    with engine.connect() as conn:
        return dict(conn.execute(text("SELECT id, categories FROM skills ORDER BY id")).all())


def _categories(engine) -> dict[str, str]:
    with engine.connect() as conn:
        return dict(conn.execute(text("SELECT id, name FROM categories ORDER BY id")).all())


def _platform(engine) -> None:
    """The platform list as the seed leaves it, minus the two rows the old enum had no seed for."""
    with open(SEED_FILE, encoding="utf-8") as file:
        for row in yaml.safe_load(file)["categories"]:
            _category(engine, row["id"], row["name"])


# --- revision chain and mapping (no database) ---


def _script() -> ScriptDirectory:
    config = Config(os.path.join(ALEMBIC_DIR, "alembic.ini"))
    config.set_main_option("script_location", ALEMBIC_DIR)
    return ScriptDirectory.from_config(config)


def test_revision_chains_onto_an_existing_revision(migration):
    assert migration.revision == MIGRATION_REVISION
    assert _script().get_revision(migration.down_revision) is not None


def test_alembic_chain_has_a_single_head_and_includes_this_revision():
    script = _script()
    heads = script.get_heads()
    assert len(heads) == 1
    assert MIGRATION_REVISION in {r.revision for r in script.walk_revisions(base="base", head=heads[0])}


def test_every_old_value_has_a_target_with_a_default_name(migration):
    assert set(migration._MAPPING) == set(OLD_VALUES)
    assert set(migration._MAPPING.values()) <= set(migration._SEED)


@pytest.mark.parametrize(
    "old, target",
    [
        ("development", "engineering"),
        ("testing", "quality-assurance"),
        ("code_review", "quality-assurance"),
        ("data_analysis", "data-analytics"),
        ("documentation", "knowledge-management"),
        ("interview", "talent-acquisition"),
        ("talent_acquisition", "talent-acquisition"),
        ("other", "other"),
        ("quality_assurance", "quality-assurance"),
        ("monitoring_alerts", "monitoring-alerts"),
        ("ui_ux_design", "ui-ux-design"),
        ("migration_modernization", "migration-modernization"),
        ("engineering", "engineering"),
    ],
)
def test_mapping_of_the_old_values(migration, old, target):
    assert migration._MAPPING[old] == target


def test_seed_names_match_the_category_seed_file(migration):
    with open(SEED_FILE, encoding="utf-8") as file:
        seed = {row["id"]: row["name"] for row in yaml.safe_load(file)["categories"]}

    assert {k: v for k, v in migration._SEED.items() if k in seed} == seed
    assert set(migration._SEED) - set(seed) == {"talent-acquisition", "other"}


# --- Postgres ---


@_needs_pg
def test_a_missing_target_is_inserted_with_its_default_id_and_name(engine, migration):
    _category(engine, "support", "Support")
    _skill(engine, "s1", ["development"])

    _run(engine, migration.upgrade)

    assert _skills(engine)["s1"] == ["engineering"]
    assert _categories(engine)["engineering"] == "Engineering"


@_needs_pg
def test_a_target_under_another_id_is_reused_by_name(engine, migration):
    _category(engine, "6f1c9d2e-uuid", "Quality Assurance")
    _skill(engine, "s1", ["testing"])

    _run(engine, migration.upgrade)

    assert _skills(engine)["s1"] == ["6f1c9d2e-uuid"]
    assert "quality-assurance" not in _categories(engine)


@_needs_pg
def test_a_deleted_target_that_a_skill_uses_is_recreated(engine, migration):
    _platform(engine)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM categories WHERE id = 'devops'"))
    _skill(engine, "s1", ["devops"])

    _run(engine, migration.upgrade)

    assert _skills(engine)["s1"] == ["devops"]
    assert _categories(engine)["devops"] == "DevOps"


@_needs_pg
def test_a_deleted_target_that_no_skill_uses_is_not_recreated(engine, migration):
    _platform(engine)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM categories WHERE id IN ('devops', 'presales')"))
    _skill(engine, "s1", ["engineering"])

    _run(engine, migration.upgrade)

    assert "devops" not in _categories(engine)
    assert "presales" not in _categories(engine)


@_needs_pg
def test_talent_acquisition_under_a_uuid_is_reused(engine, migration):
    _platform(engine)
    _category(engine, "ta-uuid", "Talent Acquisition")
    _skill(engine, "s1", ["interview", "talent_acquisition"])

    _run(engine, migration.upgrade)

    assert _skills(engine)["s1"] == ["ta-uuid"]
    assert "talent-acquisition" not in _categories(engine)


@_needs_pg
def test_other_under_a_uuid_is_reused(engine, migration):
    _platform(engine)
    _category(engine, "other-uuid", "Other")
    _skill(engine, "s1", ["other", "something-unknown"])

    _run(engine, migration.upgrade)

    assert _skills(engine)["s1"] == ["other-uuid"]
    assert "other" not in _categories(engine)


@_needs_pg
def test_testing_and_code_review_become_one_quality_assurance(engine, migration):
    _platform(engine)
    _skill(engine, "s1", ["testing", "code_review"])
    _skill(engine, "s2", ["code_review", "quality_assurance", "testing"])

    _run(engine, migration.upgrade)

    assert _skills(engine) == {"s1": ["quality-assurance"], "s2": ["quality-assurance"]}


@_needs_pg
def test_rows_that_are_not_arrays_and_empty_arrays_are_untouched(engine, migration):
    _platform(engine)
    untouched = {
        "sql-null": None,
        "empty": [],
        "json-null": None,
        "scalar-string": "development",
        "scalar-number": 7,
        "object": {"development": 1},
    }
    for skill_id, value in untouched.items():
        _skill(engine, skill_id, "SQL NULL" if skill_id == "sql-null" else value)
    before = _skills(engine)

    _run(engine, migration.upgrade)

    assert _skills(engine) == before
    assert before["sql-null"] is None
    assert before["scalar-string"] == "development"


@_needs_pg
def test_a_non_string_element_is_skipped(engine, migration):
    _platform(engine)
    _skill(engine, "s1", ["development", 7, None, {"a": 1}, ["testing"]])

    _run(engine, migration.upgrade)

    assert _skills(engine)["s1"] == ["engineering"]


@_needs_pg
def test_an_unknown_value_becomes_other(engine, migration):
    _platform(engine)
    _skill(engine, "s1", ["no_such_category", "engineering"])

    _run(engine, migration.upgrade)

    assert _skills(engine)["s1"] == ["other", "engineering"]
    assert _categories(engine)["other"] == "Other"


@_needs_pg
def test_an_id_already_on_the_platform_list_is_unchanged(engine, migration):
    _platform(engine)
    _category(engine, "custom-1", "Custom One")
    _skill(engine, "s1", ["custom-1", "development", "quality-assurance"])

    _run(engine, migration.upgrade)

    assert _skills(engine)["s1"] == ["custom-1", "engineering", "quality-assurance"]


@_needs_pg
def test_running_it_again_changes_nothing(engine, migration):
    _platform(engine)
    _category(engine, "6f1c9d2e-uuid", "Talent Acquisition")
    _skill(engine, "s1", ["development", "interview", "other"])
    _skill(engine, "s2", ["testing", "unknown", 5])
    _skill(engine, "s3", "SQL NULL")
    _run(engine, migration.upgrade)
    skills, categories = _skills(engine), _categories(engine)

    _run(engine, migration.upgrade)

    assert (_skills(engine), _categories(engine)) == (skills, categories)


@_needs_pg
def test_talent_acquisition_and_other_exist_after_upgrading_an_empty_skills_table(engine, migration):
    _platform(engine)

    _run(engine, migration.upgrade)

    categories = _categories(engine)
    assert categories["talent-acquisition"] == "Talent Acquisition"
    assert categories["other"] == "Other"
    assert _skills(engine) == {}


@_needs_pg
def test_a_skill_never_ends_with_more_entries_than_it_had(engine, migration):
    _platform(engine)
    stored = {f"s-{i}": OLD_VALUES[i : i + 3] for i in range(len(OLD_VALUES) - 2)}
    for skill_id, value in stored.items():
        _skill(engine, skill_id, value)

    _run(engine, migration.upgrade)

    migrated = _skills(engine)
    assert all(1 <= len(migrated[skill_id]) <= len(value) for skill_id, value in stored.items())
    assert all(len(set(value)) == len(value) for value in migrated.values())
    assert all(category in _categories(engine) for value in migrated.values() for category in value)


@_needs_pg
def test_downgrade_is_a_no_op(engine, migration):
    _platform(engine)
    _skill(engine, "s1", ["development"])
    _run(engine, migration.upgrade)
    skills, categories = _skills(engine), _categories(engine)

    _run(engine, migration.downgrade)

    assert (_skills(engine), _categories(engine)) == (skills, categories)
