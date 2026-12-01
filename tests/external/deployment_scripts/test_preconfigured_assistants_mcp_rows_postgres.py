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

"""The preconfigured-assistants script stores template MCP servers as rows (EPMCDME-16490).

Create from a template, update when the template list changes, no row write when it does not,
and delete of a disabled assistant cascades its rows.
"""

# ruff: noqa: F811  (the `pg_engine` fixture is imported from mcp_rows_pg_support)

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from codemie.rest_api.models.assistant import Assistant
from external.deployment_scripts import preconfigured_assistants as script
from tests.codemie.rest_api.models.mcp_rows_pg_support import (
    LIVE,
    LIVE_2,
    Statements,
    as_rows,
    assistant_row_ids,
    assistant_rows,
    entry,
    pg_engine,  # noqa: F401 - fixture
    requires_pg,
)

pytestmark = requires_pg

SLUG = "pre-mcp"
TEMPLATE_LIST = [entry("link", LIVE), entry("off", LIVE_2, enabled=False), entry("bare", None, command="npx")]


@pytest.fixture
def template(monkeypatch):
    holder = {"template": _template(TEMPLATE_LIST)}
    monkeypatch.setattr(script.assistant_service, "get_assistant_template_by_slug", lambda slug: holder["template"])
    monkeypatch.setattr(script, "get_all_contexts", lambda slug, template: [])
    monkeypatch.setattr(script, "get_assistant_index_name", lambda slug: None)
    monkeypatch.setattr(script.GuardrailService, "remove_guardrail_assignments_for_entity", MagicMock())
    monkeypatch.setattr(type(script.customer_config), "get_assistant_model_override", lambda self, slug: "gpt-4o")
    return holder


def _template(entries) -> Assistant:
    return Assistant(name="Pre", description="d", system_prompt="p", slug=SLUG, mcp_servers=entries)


def _stored() -> Assistant:
    return Assistant.get_by_fields({"slug.keyword": SLUG})


def test_create_stores_the_template_list(pg_engine, template):
    script.create_preconfigured_assistant(SLUG, "demo")

    assert assistant_rows(pg_engine, _stored().id) == as_rows(TEMPLATE_LIST)


def test_template_change_replaces_rows(pg_engine, template):
    script.create_preconfigured_assistant(SLUG, "demo")
    new_list = [entry("new", LIVE_2), *TEMPLATE_LIST[:1]]
    template["template"] = _template(new_list)

    script.create_preconfigured_assistant(SLUG, "demo")

    assert assistant_rows(pg_engine, _stored().id) == as_rows(new_list)


def test_unchanged_template_writes_no_rows(pg_engine, template):
    script.create_preconfigured_assistant(SLUG, "demo")
    assistant_id = _stored().id
    before = assistant_row_ids(pg_engine, assistant_id)

    with Statements(pg_engine) as statements:
        script.create_preconfigured_assistant(SLUG, "demo")

    assert statements.row_writes == []
    assert assistant_row_ids(pg_engine, assistant_id) == before


def test_delete_disabled_assistant_cascades_rows(pg_engine, template):
    script.create_preconfigured_assistant(SLUG, "demo")
    assistant_id = _stored().id

    assert script.delete_disabled_assistant(SLUG) is True

    assert assistant_rows(pg_engine, assistant_id) == []
