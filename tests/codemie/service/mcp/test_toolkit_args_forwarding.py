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


"""MCP tool args must reach invoke_tool unchanged (EPMCDME-15972)."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.tools.base import ToolException

from codemie.service.mcp.client import MCPConnectClient
from codemie.service.mcp.models import (
    MCPServerConfig,
    MCPToolContentItem,
    MCPToolDefinition,
    MCPToolInvocationResponse,
)
from codemie.service.mcp.toolkit import MCPToolkit


def _toolkit(input_schema) -> tuple[MCPToolkit, MagicMock]:
    client = MagicMock(spec=MCPConnectClient)
    client.invoke_tool = AsyncMock(
        return_value=MCPToolInvocationResponse(content=[MCPToolContentItem(type="text", text="ok")])
    )
    toolkit = MCPToolkit(
        name="tk",
        description="d",
        mcp_client=client,
        mcp_server_config=MCPServerConfig(command="npx", args=[]),
        tools_definitions=[MCPToolDefinition(name="my_tool", description="d", inputSchema=input_schema)],
    )
    assert len(toolkit.tools) == 1
    return toolkit, client


DECLARED = {
    "type": "object",
    "properties": {
        "names": {"type": "string"},
        "id": {"type": "integer"},
        "externalIds": {"type": "array", "items": {"type": "string"}},
        "nested": {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
        },
    },
}


@pytest.mark.parametrize(
    "schema,args",
    [
        (DECLARED, {"names": "x"}),
        (DECLARED, {"id": 5}),
        (DECLARED, {"externalIds": ["1", "2"]}),
        (DECLARED, {"nested": {"a": "q", "b": 2}}),
        ({"type": "object"}, {"names": "x", "externalIds": ["1"]}),
        ({"type": "object", "properties": {}}, {"names": "x", "externalIds": ["1"]}),
        ({}, {"names": "x", "id": 3}),
    ],
)
def test_args_forwarded_unchanged(schema, args):
    toolkit, client = _toolkit(schema)
    tool = toolkit.tools[0]

    tool.invoke(dict(args))

    forwarded = client.invoke_tool.call_args.kwargs["tool_args"]
    assert {k: v.model_dump() if hasattr(v, "model_dump") else v for k, v in forwarded.items()} == args


def test_unconvertible_property_keeps_supported_declarations_and_validation():
    schema = {
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/Missing"}, "q": {"type": "string"}},
        "required": ["q"],
    }
    with patch("codemie.service.mcp.toolkit.logger") as mock_logger:
        toolkit, client = _toolkit(schema)
    tool = toolkit.tools[0]

    assert set(tool.tool_call_schema.model_fields) == {"x", "q"}
    assert any("'x'" in str(c.args[0]) for c in mock_logger.warning.call_args_list)

    tool.invoke({"q": "a", "x": [1]})
    assert client.invoke_tool.call_args.kwargs["tool_args"] == {"q": "a", "x": [1]}

    client.invoke_tool.reset_mock()
    tool.invoke({"x": 1})  # missing required q
    tool.invoke({"q": "a", "bogus": 1})  # undeclared key
    client.invoke_tool.assert_not_called()


def test_undeclared_key_rejected_by_name():
    toolkit, client = _toolkit({"type": "object", "properties": {"names": {"type": "string"}}})

    tool = toolkit.tools[0]
    with pytest.raises(ToolException, match="bogus"):
        tool._parse_input({"names": "a", "bogus": 1}, None)

    tool.invoke({"names": "a", "bogus": 1})  # error is handed back to the LLM, never sent to the server

    client.invoke_tool.assert_not_called()


@pytest.mark.parametrize("fragment", [{"description": "ids"}, {"title": "Externalids"}])
def test_annotation_only_property_maps_to_any(fragment):
    toolkit, client = _toolkit({"type": "object", "properties": {"externalIds": fragment}})
    tool = toolkit.tools[0]

    assert "externalIds" in tool.tool_call_schema.model_fields
    tool.invoke({"externalIds": ["1"]})
    assert client.invoke_tool.call_args.kwargs["tool_args"] == {"externalIds": ["1"]}
    with pytest.raises(ToolException, match="bogus"):
        tool._parse_input({"externalIds": ["1"], "bogus": 1}, None)


def test_unsupported_keyword_fragment_is_declared_as_any():
    schema = {"type": "object", "properties": {"externalIds": {"const": "x"}}}
    toolkit, client = _toolkit(schema)

    assert "externalIds" in toolkit.tools[0].tool_call_schema.model_fields
    toolkit.tools[0].invoke({"externalIds": "x"})
    assert client.invoke_tool.call_args.kwargs["tool_args"] == {"externalIds": "x"}


@pytest.mark.parametrize(
    "schema,args",
    [
        (DECLARED, {"nested": {"a": "q", "bogus": 1}}),
        (
            {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "items": {"type": "object", "properties": {"a": {"type": "string"}}},
                    }
                },
            },
            {"items": [{"a": "q", "bogus": 1}]},
        ),
    ],
)
def test_nested_undeclared_key_rejected_by_name(schema, args):
    toolkit, client = _toolkit(schema)

    with pytest.raises(ToolException, match="bogus"):
        toolkit.tools[0]._parse_input(args, None)

    toolkit.tools[0].invoke(args)
    client.invoke_tool.assert_not_called()


def test_additional_properties_true_allows_extra_keys():
    schema = {"type": "object", "properties": {"names": {"type": "string"}}, "additionalProperties": True}
    toolkit, client = _toolkit(schema)

    toolkit.tools[0].invoke({"names": "x", "extra": 1})

    assert client.invoke_tool.call_args.kwargs["tool_args"] == {"names": "x", "extra": 1}


def test_allof_schema_keeps_declared_fields():
    schema = {"type": "object", "allOf": [{"type": "object", "properties": {"names": {"type": "string"}}}]}
    toolkit, _ = _toolkit(schema)

    assert "names" in toolkit.tools[0].tool_call_schema.model_json_schema()["properties"]


def test_closed_empty_schema_rejects_arguments():
    toolkit, client = _toolkit({"type": "object", "properties": {}, "additionalProperties": False})

    with pytest.raises(ToolException, match="invented"):
        toolkit.tools[0]._parse_input({"invented": 1}, None)

    toolkit.tools[0].invoke({"invented": 1})
    client.invoke_tool.assert_not_called()


def test_referenced_object_with_additional_properties_true_allows_extra_keys():
    schema = {
        "type": "object",
        "properties": {"filter": {"$ref": "#/$defs/Filter"}},
        "$defs": {"Filter": {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True}},
    }
    toolkit, client = _toolkit(schema)

    toolkit.tools[0].invoke({"filter": {"a": "q", "extra": 1}})

    assert client.invoke_tool.call_args.kwargs["tool_args"]["filter"].model_dump() == {"a": "q", "extra": 1}


def test_referenced_object_without_additional_properties_still_rejects_extra_keys():
    schema = {
        "type": "object",
        "properties": {"filter": {"$ref": "#/$defs/Filter"}},
        "$defs": {"Filter": {"type": "object", "properties": {"a": {"type": "string"}}}},
    }
    toolkit, client = _toolkit(schema)

    with pytest.raises(ToolException, match="bogus"):
        toolkit.tools[0]._parse_input({"filter": {"a": "q", "bogus": 1}}, None)


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_composed_object_with_additional_properties_true_allows_extra_keys(keyword):
    branch = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True}
    schema = {"type": "object", "properties": {"filter": {keyword: [branch, {"type": "null"}]}}}
    toolkit, client = _toolkit(schema)

    toolkit.tools[0].invoke({"filter": {"a": "q", "extra": 1}})

    assert client.invoke_tool.call_args.kwargs["tool_args"]["filter"].model_dump() == {"a": "q", "extra": 1}


def test_composed_object_without_additional_properties_still_rejects_extra_keys():
    branch = {"type": "object", "properties": {"a": {"type": "string"}}}
    schema = {"type": "object", "properties": {"filter": {"anyOf": [branch, {"type": "null"}]}}}
    toolkit, _ = _toolkit(schema)

    with pytest.raises(ToolException, match="bogus"):
        toolkit.tools[0]._parse_input({"filter": {"a": "q", "bogus": 1}}, None)


def test_allof_inherited_object_with_additional_properties_true_allows_extra_keys():
    filter_node = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": True}
    schema = {"type": "object", "allOf": [{"type": "object", "properties": {"filter": filter_node}}]}
    toolkit, client = _toolkit(schema)

    toolkit.tools[0].invoke({"filter": {"a": "q", "extra": 1}})

    assert client.invoke_tool.call_args.kwargs["tool_args"]["filter"].model_dump() == {"a": "q", "extra": 1}


@pytest.mark.parametrize("keyword", ["anyOf", "oneOf"])
def test_top_level_composed_schema_with_open_branch_allows_extra_keys(keyword):
    branch = {"type": "object", "properties": {"names": {"type": "string"}}, "additionalProperties": True}
    toolkit, client = _toolkit({keyword: [branch]})

    toolkit.tools[0].invoke({"names": "x", "extra": 1})

    assert client.invoke_tool.call_args.kwargs["tool_args"] == {"names": "x", "extra": 1}


def test_top_level_composed_schema_without_open_branch_still_rejects_extra_keys():
    branch = {"type": "object", "properties": {"names": {"type": "string"}}}
    toolkit, _ = _toolkit({"anyOf": [branch]})

    with pytest.raises(ToolException, match="extra"):
        toolkit.tools[0]._parse_input({"names": "x", "extra": 1}, None)


def test_typed_additional_properties_forwards_valid_and_rejects_invalid_values():
    toolkit, client = _toolkit({"type": "object", "additionalProperties": {"type": "integer"}})

    toolkit.tools[0].invoke({"count": 3})
    assert client.invoke_tool.call_args.kwargs["tool_args"] == {"count": 3}

    client.invoke_tool.reset_mock()
    with pytest.raises(ToolException, match="count"):
        toolkit.tools[0]._parse_input({"count": "invalid"}, None)
    toolkit.tools[0].invoke({"count": "invalid"})
    client.invoke_tool.assert_not_called()


def test_typed_additional_properties_validated_alongside_declared_fields():
    schema = {
        "type": "object",
        "properties": {"names": {"type": "string"}},
        "additionalProperties": {"type": "integer"},
    }
    toolkit, client = _toolkit(schema)

    toolkit.tools[0].invoke({"names": "x", "count": 3})
    assert client.invoke_tool.call_args.kwargs["tool_args"] == {"names": "x", "count": 3}

    client.invoke_tool.reset_mock()
    with pytest.raises(ToolException, match="count"):
        toolkit.tools[0]._parse_input({"names": "x", "count": "invalid"}, None)
    toolkit.tools[0].invoke({"names": "x", "count": "invalid"})
    client.invoke_tool.assert_not_called()
