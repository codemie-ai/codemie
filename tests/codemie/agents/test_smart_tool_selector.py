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

"""Unit tests for SmartToolSelector.

CR-001 regression: the design's testing approach requires a regression test proving
SmartToolSelector (automatic-selection mechanism #2) never reintroduces a tool that
toolkit governance already dropped from the registry. SmartToolSelector itself makes no
governance decision - by the time it runs, ToolkitService.get_tools() has already called
filter_toolkits_by_policy() and built `tool_registry` only from the approved result. The
guarantee this module must uphold is structural: it can only ever return tools that are
already present in `tool_registry`, so a blocked tool absent from that registry can never
be reintroduced, however the underlying semantic search (ToolkitLookupService) responds.
"""

from unittest.mock import Mock, patch

from codemie_tools.base.models import Tool, ToolKit

from codemie.agents.smart_tool_selector import SmartToolSelector


def _tool(name: str) -> Mock:
    tool = Mock()
    tool.name = name
    return tool


class TestSelectToolsNeverReintroducesBlockedTool:
    def test_search_result_outside_registry_is_dropped(self):
        """A blocked tool absent from tool_registry (governance already removed it
        upstream) must never appear in select_tools' output, even if the underlying
        search service returns it anyway (e.g. a filter bug in ToolkitLookupService)."""
        approved_tool = _tool("approved_tool")
        registry = {"id-approved": approved_tool}
        selector = SmartToolSelector(registry, default_limit=5)

        # Search returns both an approved tool and a "blocked_tool" that governance
        # already dropped from the registry - simulating tool_names_filter not being
        # honored by the search backend.
        toolkits = [
            ToolKit(toolkit="Git", tools=[Tool(name="approved_tool"), Tool(name="blocked_tool")]),
        ]

        with patch("codemie.agents.smart_tool_selector.ToolkitLookupService") as mock_lookup:
            mock_lookup.get_tools_by_query.return_value = toolkits
            tool_ids, tools = selector.select_tools("find a tool")

        assert tool_ids == ["id-approved"]
        assert tools == [approved_tool]
        assert all(t.name != "blocked_tool" for t in tools)

    def test_only_blocked_tools_returned_by_search_yields_empty_selection(self):
        """If every tool the search backend returns is outside the registry, selection
        must come back empty rather than falling back to some other source."""
        registry: dict[str, Mock] = {}
        selector = SmartToolSelector(registry, default_limit=3)

        toolkits = [ToolKit(toolkit="Git", tools=[Tool(name="blocked_tool")])]

        with patch("codemie.agents.smart_tool_selector.ToolkitLookupService") as mock_lookup:
            mock_lookup.get_tools_by_query.return_value = toolkits
            tool_ids, tools = selector.select_tools("find a tool")

        assert tool_ids == []
        assert tools == []

    def test_search_exception_falls_back_to_empty_selection_not_full_registry(self):
        """A search failure must degrade to an empty selection, never to silently
        returning the whole (possibly larger, pre-narrowing) registry."""
        registry = {"id-approved": _tool("approved_tool")}
        selector = SmartToolSelector(registry, default_limit=3)

        with patch("codemie.agents.smart_tool_selector.ToolkitLookupService") as mock_lookup:
            mock_lookup.get_tools_by_query.side_effect = RuntimeError("search backend down")
            tool_ids, tools = selector.select_tools("find a tool")

        assert tool_ids == []
        assert tools == []


class TestSelectToolsHappyPath:
    def test_returns_matching_tools_from_registry(self):
        tool_a = _tool("tool_a")
        tool_b = _tool("tool_b")
        registry = {"id-a": tool_a, "id-b": tool_b}
        selector = SmartToolSelector(registry, default_limit=5)

        toolkits = [ToolKit(toolkit="Git", tools=[Tool(name="tool_a"), Tool(name="tool_b")])]

        with patch("codemie.agents.smart_tool_selector.ToolkitLookupService") as mock_lookup:
            mock_lookup.get_tools_by_query.return_value = toolkits
            tool_ids, tools = selector.select_tools("find tools")

        assert set(tool_ids) == {"id-a", "id-b"}
        assert set(tools) == {tool_a, tool_b}

    def test_passes_available_tool_names_as_filter(self):
        registry = {"id-a": _tool("tool_a"), "id-b": _tool("tool_b")}
        selector = SmartToolSelector(registry, default_limit=5)

        with patch("codemie.agents.smart_tool_selector.ToolkitLookupService") as mock_lookup:
            mock_lookup.get_tools_by_query.return_value = []
            selector.select_tools("find tools", limit=2)

        call_kwargs = mock_lookup.get_tools_by_query.call_args.kwargs
        assert set(call_kwargs["tool_names_filter"]) == {"tool_a", "tool_b"}
        assert call_kwargs["limit"] == 4  # search_limit = limit * 2

    def test_respects_limit(self):
        registry = {f"id-{i}": _tool(f"tool_{i}") for i in range(5)}
        selector = SmartToolSelector(registry, default_limit=5)

        toolkits = [ToolKit(toolkit="Git", tools=[Tool(name=f"tool_{i}") for i in range(5)])]

        with patch("codemie.agents.smart_tool_selector.ToolkitLookupService") as mock_lookup:
            mock_lookup.get_tools_by_query.return_value = toolkits
            tool_ids, tools = selector.select_tools("find tools", limit=2)

        assert len(tool_ids) == 2
        assert len(tools) == 2


class TestGetDefaultToolsOnlyFromRegistry:
    def test_default_tools_never_exceed_registry_contents(self):
        """Defaults are a straight slice of tool_registry - governance's upstream filter
        is what keeps a blocked tool out, since it can never be in the registry."""
        registry = {"id-a": _tool("tool_a"), "id-b": _tool("tool_b")}
        selector = SmartToolSelector(registry, default_limit=5)

        tool_ids, tools = selector.get_default_tools(count=10)

        assert set(tool_ids) == {"id-a", "id-b"}
        assert len(tools) == 2


class TestGetToolsByCategoryOnlyFromRegistry:
    def test_category_selection_never_exceeds_registry_contents(self):
        tool_a = _tool("tool_a")
        tool_a.metadata = {"category": "code"}
        registry = {"id-a": tool_a}
        selector = SmartToolSelector(registry, default_limit=5)

        tool_ids, tools = selector.get_tools_by_category("code")

        assert tool_ids == ["id-a"]
        assert tools == [tool_a]
