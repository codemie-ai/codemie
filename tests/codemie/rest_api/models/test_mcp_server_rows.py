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

"""Converters between MCPServerDetails entries and rows, and the mcp_servers setter on Assistant and Skill."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from codemie_tools.base.models import CredentialTypes

from codemie.rest_api.models.assistant import Assistant, MCPServerDetails, VirtualAssistant
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer
from codemie.rest_api.models.settings import CredentialValues, SettingsBase
from codemie.rest_api.models.skill import Skill
from codemie.service.mcp.models import MCPServerConfig

_ASSISTANT = (Assistant, {"name": "a", "description": "d", "system_prompt": "p"})
_SKILL = (Skill, {"name": "s", "description": "d", "content": "c"})
_DEDICATED = ("name", "enabled", "use_custom_config", "mcp_config_id", "config")


def _settings(alias: str) -> SettingsBase:
    return SettingsBase(
        id=f"s-{alias}",
        project_name="demo",
        alias=alias,
        credential_type=CredentialTypes.JIRA,
        credential_values=[CredentialValues(key="TOKEN", value="secret-value")],
    )


def _full_entry(name: str = "full", **kw) -> MCPServerDetails:
    data = {
        "name": name,
        "description": "desc",
        "enabled": True,
        "mcp_config_id": "cfg-1",
        "use_custom_config": False,
        "allow_user_context": True,
        "mcp_connect_url": "http://mcp-connect:3000",
        "tools_tokens_size_limit": 1234,
        "command": "npx",
        "arguments": "-y pkg",
        "config": MCPServerConfig(command="npx", args=["-y", "pkg"], env={"A": "1"}),
        "settings": _settings("env"),
        "integration_alias": "alias",
        "mcp_connect_auth_token": _settings("auth"),
        "resolve_dynamic_values_in_arguments": True,
        "tools": ["t1", "t2"],
    }
    data.update(kw)
    return MCPServerDetails(**data)


@pytest.mark.parametrize("row_cls", [AssistantMcpServer, SkillMcpServer])
class TestRowConverters:
    def test_fully_populated_entry_round_trips(self, row_cls):
        entry = _full_entry()

        row = row_cls.from_entry(entry, 3)

        assert row.position == 3
        assert (row.name, row.enabled, row.use_custom_config, row.mcp_config_id) == ("full", True, False, "cfg-1")
        assert row.config == entry.config.model_dump()
        assert not set(_DEDICATED) & set(row.options)
        assert {"settings", "mcp_connect_auth_token", "tools", "description", "command"} <= set(row.options)
        assert row.to_entry() == entry

    def test_options_hold_every_other_key(self, row_cls):
        expected = set(MCPServerDetails.model_fields) - set(_DEDICATED)

        assert set(row_cls.from_entry(_full_entry(), 0).options) == expected

    def test_empty_config_is_stored_as_null(self, row_cls):
        row = row_cls.from_entry({"name": "x", "config": {}}, 0)

        assert row.config is None
        assert row_cls.from_entry(MCPServerDetails(name="x"), 0).config is None
        assert row.to_entry().config is None

    def test_accepts_plain_dict(self, row_cls):
        row = row_cls.from_entry({"name": "x", "enabled": False, "tools": ["a"]}, 1)

        assert row.to_entry() == MCPServerDetails(name="x", enabled=False, tools=["a"])

    def test_reader_ignores_unknown_legacy_option_key(self, row_cls):
        row = row_cls(position=0, name="x", options={"description": "d", "legacy_key": 1})

        assert row.to_entry().description == "d"

    def test_null_bytes_are_removed_like_pydantic_list_type(self, row_cls):
        row = row_cls.from_entry(MCPServerDetails(name="x", description="a\x00b"), 0)

        assert row.options["description"] == "ab"


@pytest.mark.parametrize("model_cls, kwargs", [_ASSISTANT, _SKILL])
class TestMcpServersProperty:
    def test_constructor_routes_to_setter(self, model_cls, kwargs):
        entries = [_full_entry("one"), _full_entry("two", mcp_config_id=None, use_custom_config=True)]

        obj = model_cls(**kwargs, mcp_servers=entries)

        assert [r.position for r in obj.mcp_server_rows] == [0, 1]
        assert obj.mcp_servers == entries
        assert obj.model_dump()["mcp_servers"][0]["name"] == "one"

    def test_setter_is_noop_on_equal_list(self, model_cls, kwargs):
        obj = model_cls(**kwargs, mcp_servers=[_full_entry("one"), _full_entry("two")])
        rows_before = list(obj.mcp_server_rows)

        obj.mcp_servers = [_full_entry("one"), _full_entry("two")]
        obj.mcp_servers = [e.model_dump() for e in obj.mcp_servers]

        assert all(a is b for a, b in zip(obj.mcp_server_rows, rows_before, strict=True))

    def test_setter_replaces_and_renumbers_on_change(self, model_cls, kwargs):
        obj = model_cls(**kwargs, mcp_servers=[_full_entry("one")])

        obj.mcp_servers = [_full_entry("two"), _full_entry("one")]

        assert [(r.position, r.name) for r in obj.mcp_server_rows] == [(0, "two"), (1, "one")]

    def test_dump_round_trip_builds_equal_copy(self, model_cls, kwargs):
        obj = model_cls(**kwargs, mcp_servers=[_full_entry("one")])

        copy = model_cls(**obj.model_dump())

        assert copy.mcp_servers == obj.mcp_servers
        assert copy.mcp_server_rows[0] is not obj.mcp_server_rows[0]

    def test_typed_in_json_schema(self, model_cls, kwargs):
        schema = model_cls.model_json_schema(mode="serialization")

        assert schema["properties"]["mcp_servers"]["items"] == {"$ref": "#/$defs/MCPServerDetails"}


@pytest.mark.parametrize("model_cls, kwargs", [_ASSISTANT, _SKILL])
class TestUnreadableRows:
    """A stored row that no longer validates is skipped on read, like the old JSON column did."""

    @staticmethod
    def _with_bad_row(model_cls, kwargs):
        obj = model_cls(**kwargs, mcp_servers=[_full_entry("good-1"), _full_entry("good-2")])
        # A legacy entry whose command is outside the allowed list: it has a name, so the backfill copies it.
        obj.mcp_server_rows[0].options = {**obj.mcp_server_rows[0].options, "command": "rm -rf /"}
        return obj

    def test_read_skips_the_bad_row_and_keeps_the_rest(self, model_cls, kwargs):
        obj = self._with_bad_row(model_cls, kwargs)

        with patch("codemie.rest_api.models.mcp_rows.logger") as logger:
            assert [e.name for e in obj.mcp_servers] == ["good-2"]
            assert [e["name"] for e in obj.model_dump()["mcp_servers"]] == ["good-2"]

        message = logger.warning.call_args[0][0]
        assert "MCP server row skipped" in message
        assert "fields=['command']" in message
        assert "rm -rf" not in message  # ids and field names only, never entry content

    def test_write_with_the_readable_entries_replaces_the_bad_row(self, model_cls, kwargs):
        obj = self._with_bad_row(model_cls, kwargs)

        obj.mcp_servers = obj.mcp_servers  # what an unchanged re-save does

        assert [r.name for r in obj.mcp_server_rows] == ["good-2"]
        assert [r.position for r in obj.mcp_server_rows] == [0]


def test_virtual_assistant_keeps_plain_field():
    virtual = VirtualAssistant(name="a", description="d", system_prompt="p", mcp_servers=[_full_entry("one")])

    assert virtual.mcp_servers == [_full_entry("one")]
    assert not hasattr(virtual, "mcp_server_rows")
