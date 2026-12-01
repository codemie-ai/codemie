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

"""Per-entry rule and rebuild of workflow MCP projection rows (EPMCDME-16640)."""

import pytest

from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.service.mcp.access_control import entry_row_decision, rebuild_workflow_rows


@pytest.mark.parametrize(
    ("enabled", "custom", "config_id", "existing", "expected"),
    [
        (True, False, "a", {"a"}, "keep"),
        (True, False, "a", set(), "drop"),
        (False, False, "a", {"a"}, "keep"),
        (False, False, "a", set(), "drop"),
        (True, True, "a", {"a"}, "keep"),
        (True, True, "a", set(), "keep_without_id"),
        (True, False, None, set(), "keep"),
        (True, False, "", set(), "keep"),
    ],
)
def test_rebuild_entry_row_decision(enabled, custom, config_id, existing, expected):
    assert entry_row_decision(enabled, custom, config_id, existing) == expected


def test_rebuild_same_mcp_in_two_nodes_gives_two_rows():
    assistants = [
        {"id": "a1", "mcp_servers": [{"name": "s", "mcp_config_id": "c1"}]},
        {"id": "a2", "mcp_servers": [{"name": "s", "mcp_config_id": "c1"}]},
    ]
    rows = rebuild_workflow_rows(assistants, [], {"c1"})
    assert [(r["node_kind"], r["node_id"], r["position"], r["mcp_config_id"]) for r in rows] == [
        ("assistant", "a1", 0, "c1"),
        ("assistant", "a2", 0, "c1"),
    ]


def test_rebuild_tool_node_and_models_and_decisions():
    assistants = [
        {
            "id": "a1",
            "mcp_servers": [
                {"name": "gone", "mcp_config_id": "x"},
                MCPServerDetails(name="cust", mcp_config_id="x", use_custom_config=True),
                {"name": "off", "enabled": False, "mcp_config_id": "c1"},
            ],
        }
    ]
    tools = [{"id": "t1", "mcp_server": {"name": "t", "mcp_config_id": "c1"}}]
    rows = rebuild_workflow_rows(assistants, tools, {"c1"})
    assert [
        (r["node_kind"], r["node_id"], r["position"], r["mcp_config_id"], r["enabled"], r["use_custom_config"])
        for r in rows
    ] == [
        ("assistant", "a1", 1, None, True, True),
        ("assistant", "a1", 2, "c1", False, False),
        ("tool", "t1", 0, "c1", True, False),
    ]


def test_rebuild_assistant_without_id_gives_null_node_id():
    rows = rebuild_workflow_rows([{"id": None, "mcp_servers": [{"mcp_config_id": "c1"}]}], [], {"c1"})
    assert len(rows) == 1 and rows[0]["node_id"] is None


def test_rebuild_node_with_only_assistant_id_gives_no_rows():
    assert rebuild_workflow_rows([{"id": "a1", "assistant_id": "ref"}], [{"id": "t1"}], set()) == []


@pytest.mark.parametrize("value", [None, "x", 5, {}])
def test_rebuild_non_list_input_returns_empty(value):
    assert rebuild_workflow_rows(value, value, set()) == []


@pytest.mark.parametrize("bad_id", [["c1"], {"a": 1}, 5, "", None])
def test_rebuild_ignores_non_string_config_ids_instead_of_raising(bad_id):
    rows = rebuild_workflow_rows([{"id": "a1", "mcp_servers": [{"mcp_config_id": bad_id}]}], [], {"c1"})
    assert [r["mcp_config_id"] for r in rows] == [None]
