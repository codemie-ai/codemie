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

"""Tests for ToolkitService context_override resolution."""

from unittest.mock import Mock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.service.tools.toolkit_service import ToolkitService

FIND_BY_ID = "codemie.service.tools.context_override.IndexInfo.find_by_id"
ABILITY = "codemie.service.tools.context_override.Ability"


def _index(index_id: str) -> Mock:
    index = Mock()
    index.id = index_id
    return index


class TestResolveContextOverride:
    def test_unknown_id_raises_422(self):
        with patch(FIND_BY_ID, return_value=None), patch(ABILITY):
            with pytest.raises(ExtendedHTTPException) as exc:
                ToolkitService._resolve_context_override(["missing"], Mock())
        assert exc.value.code == 422
        assert exc.value.message == "Invalid datasource: missing"

    def test_unreadable_id_raises_same_422(self):
        with patch(FIND_BY_ID, return_value=_index("secret")), patch(ABILITY) as ability:
            ability.return_value.can.return_value = False
            with pytest.raises(ExtendedHTTPException) as exc:
                ToolkitService._resolve_context_override(["secret"], Mock())
        assert exc.value.code == 422
        assert exc.value.message == "Invalid datasource: secret"

    def test_mixed_list_raises_on_bad_id(self):
        good = _index("good")
        with patch(FIND_BY_ID, side_effect=lambda i: good if i == "good" else None), patch(ABILITY) as ability:
            ability.return_value.can.return_value = True
            with pytest.raises(ExtendedHTTPException) as exc:
                ToolkitService._resolve_context_override(["good", "bad"], Mock())
        assert exc.value.message == "Invalid datasource: bad"

    def test_duplicates_removed_keeping_first_seen_order(self):
        indexes = {"a": _index("a"), "b": _index("b")}
        with patch(FIND_BY_ID, side_effect=lambda i: indexes[i]) as find, patch(ABILITY) as ability:
            ability.return_value.can.return_value = True
            result = ToolkitService._resolve_context_override(["a", "b", "a"], Mock())
        assert result == [indexes["a"], indexes["b"]]
        assert find.call_count == 2


# ---------------------------------------------------------------------------
# Wiring of the override into add_context_tools and the builders
# ---------------------------------------------------------------------------
from unittest.mock import MagicMock  # noqa: E402

from langchain_core.tools import ToolException  # noqa: E402

from codemie.core.constants import CodeIndexType  # noqa: E402
from codemie.rest_api.models.assistant import Assistant, AssistantChatRequest, Context, ContextType  # noqa: E402
from codemie.rest_api.models.index import CodeIndexInfo, KnowledgeBaseIndexInfo, ProviderIndexInfo  # noqa: E402
from codemie.rest_api.security.user import User  # noqa: E402
from codemie_tools.base.models import ToolSet  # noqa: E402

MODULE = "codemie.service.tools.toolkit_service"


def _tool(name: str) -> Mock:
    tool = Mock()
    tool.name = name
    return tool


def _ctx(name: str, ctx_type: ContextType) -> MagicMock:
    c = MagicMock(spec=Context)
    c.name = name
    c.context_type = ctx_type
    return c


def _row(index_type: str, project: str, repo: str, repo_type: str = "git") -> Mock:
    row = Mock()
    row.index_type = index_type
    row.project_name = project
    row.repo_name = repo
    row.repo_type = repo_type
    row.provider_fields.provider_id = "prov-1"
    return row


def _assistant(context: list, toolkits: list | None = None) -> MagicMock:
    assistant = MagicMock(spec=Assistant)
    assistant.id = "assistant-1"
    assistant.name = "A"
    assistant.project = "project-a"
    assistant.temperature = None
    assistant.top_p = None
    assistant.disabled_context_tools = []
    assistant.toolkits = toolkits if toolkits is not None else []
    assistant.context = context
    return assistant


def _request(override) -> Mock:
    request = Mock(spec=AssistantChatRequest)
    request.conversation_id = None
    request.history_index = None
    request.top_k = 5
    request.text = "hello"
    request.context_override = override
    return request


def _user() -> Mock:
    user = Mock(spec=User)
    user.id = "user-1"
    return user


def _provider_toolkit_cls():
    tool = _tool("provider_tool")
    tool_cls = Mock(return_value=tool)
    tool_cls.base_name = "provider_base"
    toolkit_cls = Mock()
    toolkit_cls.return_value.get_datasource_tools.return_value = [tool_cls]
    declared = Mock()
    declared.name = "provider_base"
    declared_toolkit = Mock()
    declared_toolkit.tools = [declared]
    return toolkit_cls, tool_cls, declared_toolkit


class TestAddContextToolsOverride:
    def _run(self, assistant, override, resolved=None, es=True):
        with (
            patch.object(ToolkitService, "_find_index") as find_index,
            patch.object(ToolkitService, "_find_code_index") as find_code,
            patch.object(ToolkitService, "_add_git_related_tools") as git,
            patch.object(ToolkitService, "_resolve_context_override", return_value=resolved) as resolve,
            patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=es),
            patch(f"{MODULE}.KBToolkit.get_tools", return_value=[_tool("kb_tool")]) as kb,
            patch(f"{MODULE}.CodeToolkit.get_repo_tree_tool", return_value=_tool("repo_tree")),
            patch(f"{MODULE}.CodeToolkit.search_code_tool", return_value=_tool("code_search")),
        ):
            tools = ToolkitService.add_context_tools(
                assistant=assistant, request=_request(override), llm_model="gpt-4", user=_user(), request_uuid="r"
            )
        return tools, {"find_index": find_index, "find_code": find_code, "git": git, "resolve": resolve, "kb": kb}

    def test_kb_override_skips_own_context_and_lookup(self):
        assistant = _assistant([_ctx("kb-own", ContextType.KNOWLEDGE_BASE), _ctx("code-own", ContextType.CODE)])
        row = _row("knowledge_base_confluence", "project-b", "kb-b")
        tools, m = self._run(assistant, ["kb-id"], resolved=[row])
        assert [t.name for t in tools] == ["kb_tool"]
        m["find_index"].assert_not_called()
        m["find_code"].assert_not_called()
        m["kb"].assert_called_once_with(kb_index=row, llm_model="gpt-4")

    def test_empty_override_uses_assistant_context(self):
        assistant = _assistant([_ctx("kb-own", ContextType.KNOWLEDGE_BASE)])
        kb_index = Mock(spec=KnowledgeBaseIndexInfo)
        with (
            patch.object(ToolkitService, "_resolve_context_override") as resolve,
            patch.object(ToolkitService, "_find_index", return_value=kb_index) as find_index,
            patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=True),
            patch(f"{MODULE}.KBToolkit.get_tools", return_value=[_tool("kb_tool")]) as kb,
        ):
            tools = ToolkitService.add_context_tools(
                assistant=assistant, request=_request([]), llm_model="gpt-4", user=_user(), request_uuid="r"
            )
        resolve.assert_not_called()
        assert [t.name for t in tools] == ["kb_tool"]
        assert find_index.call_args.kwargs == {
            "klass": KnowledgeBaseIndexInfo,
            "project_name": "project-a",
            "repo_name": "kb-own",
        }
        kb.assert_called_once_with(kb_index=kb_index, llm_model="gpt-4")

    def test_resolution_failure_builds_nothing(self):
        assistant = _assistant([_ctx("kb-own", ContextType.KNOWLEDGE_BASE)])
        with (
            patch.object(
                ToolkitService, "_resolve_context_override", side_effect=ExtendedHTTPException(code=422, message="x")
            ),
            patch.object(ToolkitService, "_add_kb_tools") as kb,
            patch.object(ToolkitService, "_add_code_tools") as code,
            patch.object(ToolkitService, "_add_provider_context_tools") as prov,
        ):
            with pytest.raises(ExtendedHTTPException):
                ToolkitService.add_context_tools(
                    assistant=assistant, request=_request(["bad"]), llm_model="m", user=_user(), request_uuid="r"
                )
        kb.assert_not_called()
        code.assert_not_called()
        prov.assert_not_called()

    def test_es_not_configured_with_kb_override_raises(self):
        assistant = _assistant([])
        row = _row("knowledge_base_confluence", "project-b", "kb-b")
        with pytest.raises(ToolException):
            self._run(assistant, ["kb-id"], resolved=[row], es=False)

    def test_override_without_code_logs_git_warning_and_does_not_raise(self):
        git_toolkit = Mock()
        git_toolkit.toolkit = ToolSet.GIT
        git_toolkit.settings = None  # no Git integration selected
        git_toolkit.tools = [Mock(settings=None)]
        assistant = _assistant([], toolkits=[git_toolkit])
        row = _row("knowledge_base_confluence", "project-b", "kb-b")
        with (
            patch(f"{MODULE}.logger") as log,
        ):
            tools, _ = self._run(assistant, ["kb-id"], resolved=[row])
        assert [t.name for t in tools] == ["kb_tool"]
        log.warning.assert_called_once()

    def test_code_override_passes_row_to_code_and_git_builders(self):
        assistant = _assistant([_ctx("repo", ContextType.CODE)])  # same-named repo in project A, unused
        row = _row(CodeIndexType.CODE.value, "project-b", "repo", repo_type="svn")
        tools, m = self._run(assistant, ["code-id"], resolved=[row])
        m["find_code"].assert_not_called()
        m["find_index"].assert_not_called()
        assert [t.name for t in tools] == ["repo_tree", "code_search"]
        git_kwargs = m["git"].call_args.kwargs
        assert git_kwargs["index"] is row
        assert git_kwargs["context"].name == "repo"
        assert git_kwargs["context"].context_type == ContextType.CODE


class TestBuildersWithIndex:
    def test_get_code_fields_from_row(self):
        assistant = _assistant([])
        row = _row(CodeIndexType.CODE.value, "project-b", "repo", repo_type="svn")
        with patch.object(ToolkitService, "_find_code_index") as find_code:
            fields = ToolkitService._get_code_fields(assistant, _ctx("repo", ContextType.CODE), index=row)
        find_code.assert_not_called()
        assert fields.app_name == "project-b"
        assert fields.repo_name == "repo"
        assert fields.index_type == CodeIndexType(CodeIndexType.CODE.value)
        assert fields.repo_type == "svn"

    def test_provider_builder_uses_row_and_row_project(self):
        toolkit_cls, tool_cls, declared_toolkit = _provider_toolkit_cls()
        assistant = _assistant([_ctx("prov", ContextType.PROVIDER)], toolkits=[declared_toolkit])
        row = _row("provider", "project-b", "prov")
        tools: list = []
        with (
            patch.object(ToolkitService, "_find_index") as find_index,
            patch(f"{MODULE}.ProviderToolkitsFactory.get_toolkits_for_provider", return_value=[toolkit_cls]),
        ):
            ToolkitService._add_provider_context_tools(
                tools, assistant, _ctx("prov", ContextType.PROVIDER), _user(), "r", index=row
            )
        find_index.assert_not_called()
        toolkit_cls.return_value.get_datasource_tools.assert_called_once_with(datasource=row)
        assert tool_cls.call_args.kwargs["project_id"] == "project-b"
        assert tool_cls.call_args.kwargs["datasource"] is row
        assert len(tools) == 1

    def test_git_builder_uses_row_project_for_credentials(self):
        git_toolkit = Mock()
        git_toolkit.toolkit = ToolSet.GIT
        assistant = _assistant([], toolkits=[git_toolkit])
        row = _row(CodeIndexType.CODE.value, "project-b", "repo")
        with (
            patch.object(ToolkitService, "_find_code_index") as find_code,
            patch(f"{MODULE}.ToolkitSettingService.get_git_tools_with_creds", return_value=[]) as creds,
            patch.object(ToolkitService, "filter_tools", return_value=[]),
        ):
            ToolkitService._add_git_related_tools(
                tools=[],
                context=_ctx("repo", ContextType.CODE),
                assistant=assistant,
                user_id="u",
                request_uuid="r",
                llm_model="m",
                index=row,
            )
        find_code.assert_not_called()
        assert creds.call_args.kwargs["project_name"] == "project-b"
        assert creds.call_args.kwargs["code_fields"].app_name == "project-b"

    def test_kb_builder_uses_given_row_without_project_repo_lookup(self):
        """AC8: the requested row is used; filter_by_project_and_repo is never consulted."""
        readable = _row("knowledge_base_confluence", "project-b", "dup")
        with (
            patch.object(KnowledgeBaseIndexInfo, "filter_by_project_and_repo") as by_repo,
            patch(f"{MODULE}.KBToolkit.get_tools", return_value=[_tool("kb")]) as kb,
        ):
            ToolkitService._add_kb_tools(
                [], _ctx("dup", ContextType.KNOWLEDGE_BASE), _assistant([]), "m", index=readable
            )
        by_repo.assert_not_called()
        kb.assert_called_once_with(kb_index=readable, llm_model="m")

    def test_code_and_provider_builders_never_consult_filter_by_project_and_repo(self):
        row = _row(CodeIndexType.CODE.value, "project-b", "dup")
        toolkit_cls, _, declared_toolkit = _provider_toolkit_cls()
        with (
            patch.object(CodeIndexInfo, "filter_by_project_and_repo") as code_f,
            patch.object(ProviderIndexInfo, "filter_by_project_and_repo") as prov_f,
            patch(f"{MODULE}.ProviderToolkitsFactory.get_toolkits_for_provider", return_value=[toolkit_cls]),
        ):
            ToolkitService._get_code_fields(_assistant([]), _ctx("dup", ContextType.CODE), index=row)
            ToolkitService._add_provider_context_tools(
                [],
                _assistant([], toolkits=[declared_toolkit]),
                _ctx("dup", ContextType.PROVIDER),
                _user(),
                "r",
                index=_row("provider", "project-b", "dup"),
            )
        code_f.assert_not_called()
        prov_f.assert_not_called()


# ---------------------------------------------------------------------------
# End-to-end through collect_agent_tools
# ---------------------------------------------------------------------------
class TestCollectAgentToolsOverride:
    def _collect(self, assistant, override, indexes):
        """Run collect_agent_tools with real override resolution; only I/O boundaries are patched."""
        request = _request(override)
        request.tools_config = None
        user = _user()
        user.is_admin = False
        with (
            patch(FIND_BY_ID, side_effect=lambda i: indexes.get(i)),
            patch(ABILITY) as ability,
            patch.object(ToolkitService, "_merge_skill_toolkits", return_value=[]),
            patch.object(ToolkitService, "_augment_toolkits_with_feature_flags", return_value=[]),
            patch.object(ToolkitService, "get_core_tools", return_value=[]),
            patch.object(ToolkitService, "_get_tools", return_value=([], [])),
            patch.object(ToolkitService, "_find_index") as find_index,
            patch.object(ToolkitService, "_find_code_index") as find_code,
            patch.object(ToolkitService, "_add_git_related_tools"),
            patch(f"{MODULE}.create_skill_tool_if_needed", return_value=None),
            patch(f"{MODULE}.create_skill_companion_file_tool_if_needed", return_value=None),
            patch(f"{MODULE}.instructions_for_tools", return_value=""),
            patch(f"{MODULE}.bind_script_registries"),
            patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=True),
            patch(f"{MODULE}.KBToolkit.get_tools", return_value=[_tool("kb_tool")]) as kb,
            patch(f"{MODULE}.CodeToolkit.get_repo_tree_tool", return_value=_tool("repo_tree")),
            patch(f"{MODULE}.CodeToolkit.search_code_tool", return_value=_tool("code_search")),
        ):
            ability.return_value.can.return_value = True
            result = ToolkitService.collect_agent_tools(
                assistant, request, user, "gpt-4", "r", exclude_extra_context_tools=False
            )
        return result, kb, find_index, find_code

    def test_override_yields_only_overridden_context_tools(self):
        assistant = _assistant([_ctx("own-kb", ContextType.KNOWLEDGE_BASE), _ctx("own-code", ContextType.CODE)])
        kb_row = _row("knowledge_base_confluence", "project-b", "kb-b")
        code_row = _row(CodeIndexType.CODE.value, "project-b", "code-b")
        result, kb, find_index, find_code = self._collect(
            assistant, ["kb-id", "code-id"], {"kb-id": kb_row, "code-id": code_row}
        )
        assert [t.name for t in result.tools] == ["kb_tool", "repo_tree", "code_search"]
        kb.assert_called_once_with(kb_index=kb_row, llm_model="gpt-4")
        find_index.assert_not_called()
        find_code.assert_not_called()

    def test_invalid_id_raises_422_before_any_context_tool_is_built(self):
        assistant = _assistant([_ctx("own-kb", ContextType.KNOWLEDGE_BASE)])
        kb_row = _row("knowledge_base_confluence", "project-b", "kb-b")
        with pytest.raises(ExtendedHTTPException) as exc:
            _, kb, _, _ = self._collect(assistant, ["kb-id", "missing"], {"kb-id": kb_row})
        assert exc.value.code == 422
        assert exc.value.message == "Invalid datasource: missing"


# ---------------------------------------------------------------------------
# Characterization (AR-1): file-system toolkit under a context override
# ---------------------------------------------------------------------------
class TestFileSystemToolkitIgnoresOverride:
    """Pins current behavior: get_file_system_toolkit has no access to the request, so it keeps
    the assistant's own CODE datasource in configs["code_fields"], whatever the override says.
    FileSystemToolkit.get_toolkit itself never reads "code_fields" (only user_id, root_directory,
    activate_command). Whether it should follow the override is an open decision for the owners."""

    def test_code_fields_come_from_assistant_own_code_context(self):
        from codemie.service.tools.toolkit_settings_service import ToolkitSettingService

        settings_module = "codemie.service.tools.toolkit_settings_service"
        assistant = _assistant([_ctx("own-repo", ContextType.CODE)])
        own_index = Mock()
        own_index.index_type = CodeIndexType.CODE
        own_index.repo_type = "git"
        with (
            patch(f"{settings_module}.ToolkitSettingService._find_code_index", return_value=own_index),
            patch(f"{settings_module}.ToolkitSettingService._build_image_generator", return_value=None),
            patch("codemie.service.settings.settings.SettingsService.get_file_system_config", return_value=None),
            patch(f"{settings_module}.get_llm_by_credentials"),
            patch(f"{settings_module}.FileRepositoryFactory"),
            patch(f"{settings_module}.ArtifactPublisherService"),
            patch(f"{settings_module}.FileSystemToolkit") as fs_toolkit,
        ):
            # The override only exists on the request, which this entry point never receives.
            ToolkitSettingService.get_file_system_toolkit(
                assistant=assistant, project_name="project-a", user=_user(), llm_model="gpt-4", request_uuid="r"
            )
        code_fields = fs_toolkit.get_toolkit.call_args.kwargs["configs"]["code_fields"]
        assert code_fields["app_name"] == "project-a"
        assert code_fields["repo_name"] == "own-repo"


# ---------------------------------------------------------------------------
# Real Ability / real IndexInfo rows (CR-003, CR-006, CR-007, CR-008)
# ---------------------------------------------------------------------------
from codemie.core.models import CreatedByUser  # noqa: E402
from codemie.rest_api.models.index import IndexInfo  # noqa: E402


def _real_index(index_id: str, project: str, repo: str, index_type: str, owner: str = "someone-else", visible=True):
    return IndexInfo(
        id=index_id,
        project_name=project,
        repo_name=repo,
        index_type=index_type,
        created_by=CreatedByUser(id=owner),
        project_space_visible=visible,
    )


def _real_user(projects: list[str]) -> User:
    user = User(id="user-1", project_names=projects)
    user.is_admin = False  # ENV=local forces admin at construction; the READ rule must be exercised for real
    return user


class TestRealAbilityResolution:
    def test_foreign_project_index_is_rejected_with_422(self):
        row = _real_index("x", "project-b", "kb", "knowledge_base_confluence")
        with patch(FIND_BY_ID, return_value=row), pytest.raises(ExtendedHTTPException) as exc:
            ToolkitService._resolve_context_override(["x"], _real_user(["project-a"]))
        assert exc.value.code == 422
        assert exc.value.message == "Invalid datasource: x"

    def test_not_project_visible_index_is_rejected(self):
        row = _real_index("x", "project-a", "kb", "knowledge_base_confluence", visible=False)
        with patch(FIND_BY_ID, return_value=row), pytest.raises(ExtendedHTTPException):
            ToolkitService._resolve_context_override(["x"], _real_user(["project-a"]))

    def test_shared_and_owned_indexes_resolve(self):
        shared = _real_index("s", "project-b", "kb", "knowledge_base_confluence")
        owned = _real_index("o", "project-c", "kb2", "knowledge_base_confluence", owner="user-1", visible=False)
        rows = {"s": shared, "o": owned}
        with patch(FIND_BY_ID, side_effect=lambda i: rows[i]):
            result = ToolkitService._resolve_context_override(["s", "o"], _real_user(["project-b"]))
        assert result == [shared, owned]


class TestOverrideScopeAndSameNames:
    def test_kb_override_builds_tool_scoped_to_project_b(self):
        """AC6 (KB): a project-A assistant with a project-B override gets a tool bound to B's row."""
        row_b = _real_index("kb-b-id", "project-b", "kb-b", "knowledge_base_confluence")
        assistant = _assistant([_ctx("kb-own", ContextType.KNOWLEDGE_BASE)])
        with (
            patch(FIND_BY_ID, return_value=row_b),
            patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=True),
            patch.object(ToolkitService, "_find_index") as find_index,
        ):
            tools = ToolkitService.add_context_tools(
                assistant=assistant,
                request=_request(["kb-b-id"]),
                llm_model="gpt-4",
                user=_real_user(["project-b"]),
                request_uuid="r",
            )
        find_index.assert_not_called()
        assert len(tools) == 1
        assert tools[0].index_info is row_b
        assert tools[0].index_info.project_name == "project-b"

    def test_same_named_indexes_only_requested_readable_id_is_searched(self):
        """AC8: two indexes share project/repo; the newer one is unreadable. Only the requested id is used."""
        older = _real_index("old-id", "project-b", "dup", "knowledge_base_confluence")
        newer = _real_index("new-id", "project-z", "dup", "knowledge_base_confluence")
        newer.project_name = "project-b"
        newer.project_space_visible = False  # not readable by the user
        rows = {"old-id": older, "new-id": newer}
        assistant = _assistant([])
        with (
            patch(FIND_BY_ID, side_effect=lambda i: rows.get(i)),
            patch(f"{MODULE}.ElasticSearchClient.is_configured", return_value=True),
            patch.object(KnowledgeBaseIndexInfo, "filter_by_project_and_repo") as by_repo,
        ):
            tools = ToolkitService.add_context_tools(
                assistant=assistant,
                request=_request(["old-id"]),
                llm_model="gpt-4",
                user=_real_user(["project-b"]),
                request_uuid="r",
            )
            by_repo.assert_not_called()
            assert [t.index_info for t in tools] == [older]
            with pytest.raises(ExtendedHTTPException):
                ToolkitService.add_context_tools(
                    assistant=assistant,
                    request=_request(["new-id"]),
                    llm_model="gpt-4",
                    user=_real_user(["project-a"]),
                    request_uuid="r",
                )

    def test_unsupported_code_index_type_raises_tool_exception(self):
        row = _row("svn", "project-b", "repo", repo_type="svn")
        with pytest.raises(ToolException, match="unsupported code index type 'svn'"):
            ToolkitService._get_code_fields(_assistant([]), _ctx("repo", ContextType.CODE), index=row)
