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

from __future__ import annotations

from pathlib import Path

import pytest

import codemie_acs.repository
from codemie.configs import config
from codemie_acs.repository.schema_sql import SCHEMA_PLACEHOLDER, configured_schema, render

SOURCE_DIR = Path(codemie_acs.repository.__file__).with_name("sql")
SOURCES = sorted(SOURCE_DIR.glob("*.sql"), key=lambda path: path.name)


def test_render_replaces_every_placeholder_with_the_schema():
    sql = f"CREATE TABLE {SCHEMA_PLACEHOLDER}.t (a {SCHEMA_PLACEHOLDER}.kind); SELECT 1 FROM {SCHEMA_PLACEHOLDER}.t;"

    assert render(sql, "acme") == "CREATE TABLE acme.t (a acme.kind); SELECT 1 FROM acme.t;"


def test_render_uses_the_configured_schema_when_none_is_given(monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_DB_SCHEMA", "acme")

    assert render(f"{SCHEMA_PLACEHOLDER}.t") == "acme.t"


def test_render_leaves_sql_without_a_placeholder_unchanged():
    assert render("SELECT 'codemie.t'", "acme") == "SELECT 'codemie.t'"


@pytest.mark.parametrize("schema", ["codemie", "acme", "_tenant_1", "a" * 63])
def test_a_plain_lowercase_name_is_accepted(schema, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_DB_SCHEMA", schema)

    assert configured_schema() == schema


@pytest.mark.parametrize(
    "schema",
    ["", "Acme", "1acme", "ac-me", "ac me", "acme;DROP SCHEMA x", 'ac"me', "acme.public", "a" * 64],
)
def test_a_name_that_is_not_a_plain_lowercase_identifier_is_refused(schema, monkeypatch):
    monkeypatch.setattr(config, "DEFAULT_DB_SCHEMA", schema)

    with pytest.raises(ValueError, match="DEFAULT_DB_SCHEMA"):
        configured_schema()
    with pytest.raises(ValueError, match="DEFAULT_DB_SCHEMA"):
        render(f"{SCHEMA_PLACEHOLDER}.t")


def test_render_refuses_an_explicit_schema_that_is_not_a_plain_identifier():
    with pytest.raises(ValueError, match="schema name"):
        render(f"{SCHEMA_PLACEHOLDER}.t", "acme;DROP SCHEMA x")


@pytest.mark.parametrize("source", SOURCES, ids=lambda path: path.name)
def test_a_sql_source_names_its_schema_only_through_the_placeholder(source):
    text = source.read_text(encoding="utf-8")

    assert SCHEMA_PLACEHOLDER in text
    assert "codemie." not in text
