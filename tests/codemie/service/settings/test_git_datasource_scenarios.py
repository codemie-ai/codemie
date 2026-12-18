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

"""EPMCDME-9907: datasource Git credentials and tools with two datasources (github.com and a GitLab host).

Scenarios the user reported (assistant with two code datasources, each with its own Git integration; stored
integration urls carry no trailing slash and no path: ``https://github.com`` and ``https://gitbud.epam.com``):

    (a) GitHub datasource first, GitHub integration pinned: GitHub read not available, GitLab read works.
    (b) GitHub datasource first, nothing pinned: GitHub read works, GitLab not called.
    (c) GitLab datasource first, pinned or not: both reads work.

The tests drive ``SettingsService.get_git_creds``, ``ToolkitSettingService.get_git_tools_with_creds`` and
``ToolkitService.add_context_tools`` over an in-memory store of two Git rows that emulates the SQL (credential_values
containment, no ordering). Nothing live is touched.

OUTCOME. Scenarios (a), (b) and (c) no longer reproduce with this branch's changes (confirmed by the reporter).
The pinned-integration leak described in point 2 below was the cause and is fixed here.

What the code establishes:

1. The lookup is stateless per datasource: the order of the datasources alone changes nothing
   (``test_lookup_does_not_depend_on_datasource_order``).
2. A pinned or mapped integration used to answer for EVERY repo and ignored the repo link, so a GitHub pin handed
   the GitHub token to the GitLab datasource and its Git toolkit was built with it. That was a real credential
   leak ("Bad credentials") and is fixed by the repo-URL gate (spec item 3, G1), the cause of the reported
   scenarios (a) and (b): assistant-scoped handlers
   answer a repo-link lookup only with an integration on the repo's own host
   (settings_util.setting_matches_repo_host). With a pin or mapping for another host and no matching integration,
   no credentials are returned.
3. A datasource whose Git toolkit build raised (GitLab with empty credentials, an unknown repository type)
   aborts ``add_context_tools`` (no try/except around the build in ``_add_git_related_tools``), so the tools of
   every datasource, including the code read tools already built, are lost. This predates the fix and is not changed here
   (G3), tracked for the CR-005 follow-up.

Scenarios (a) and (b) as first reported (a datasource's tools failing depending on order) were never traced
statically to a mechanism: with the user's urls, both datasources' tools are built in every order and pin
combination (``TestUserScenarios``), and the order of the datasources alone changes nothing. The reporter
confirmed that after the pinned-integration fix the scenarios no longer reproduce, so the order dependence came
from which integration a pin or mapping handed to which datasource, not from the datasource order itself.

G2 (tolerant url matching) was not built: the user's stored urls have no trailing slash or path, so a url shape
does not explain the report. A stored url with a trailing slash still resolves to nothing for an UNPINNED lookup
(``test_unpinned_lookup_by_stored_url_shape``); a pin on the same host is accepted whatever its url shape.

G3 (a failing Git toolkit build no longer aborts the other datasources) was not built: that behavior predates this
fix and is out of scope.
"""

from __future__ import annotations

import logging
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from codemie.agents.tools.code.read_files_tools import ReadFileFromStorageTool
from codemie.configs import logger as codemie_logger
from codemie.core.models import CodeFields, CodeRepoType
from codemie.rest_api.models.assistant import ContextType, ToolDetails, ToolKitDetails
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service.settings.settings import SettingsService
from codemie.service.tools.toolkit_service import ToolkitService
from codemie.service.tools.toolkit_settings_service import ToolkitSettingService
from codemie_tools.base.models import CredentialTypes, ToolSet
from codemie_tools.git.github.custom_github_api_wrapper import CustomGitHubAPIWrapper
from codemie_tools.git.gitlab.custom_gitlab_api_wrapper import CustomGitLabAPIWrapper

USER_ID = "user-1"
PROJECT = "proj"
ASSISTANT_ID = "asst-1"

GITHUB_LINK = "https://github.com/nargiz-m/docs"
GITLAB_LINK = "https://gitbud.epam.com/epm-cdme/codemie"
REPOS = {
    "github": SimpleNamespace(name="docs", link=GITHUB_LINK, repo_type=CodeRepoType.GITHUB),
    "gitlab": SimpleNamespace(name="codemie", link=GITLAB_LINK, repo_type=CodeRepoType.GITLAB),
}

GITHUB_ID = "setting-github"
GITLAB_ID = "setting-gitlab"
GITHUB_TOKEN = "token-github"
GITLAB_TOKEN = "token-gitlab"

# Stored url shapes. The user's integrations are "bare"; "slash" is the shape the ticket's preconditions write.
GITHUB_URLS = {"slash": "https://github.com/", "bare": "https://github.com"}
GITLAB_URLS = {"slash": "https://gitbud.epam.com/", "bare": "https://gitbud.epam.com"}

ORDERS = {
    "github_first": ["github", "gitlab"],
    "gitlab_first": ["gitlab", "github"],
}

# What the assistant pins. "toolkit" settings sit on the Git toolkit, "tool" settings on one of its tools.
PINS = ("none", "github_on_toolkit", "gitlab_on_toolkit", "github_on_tool")


def _git_setting(setting_id: str, url: str, token: str) -> Settings:
    return Settings(
        id=setting_id,
        user_id=USER_ID,
        project_name=PROJECT,
        credential_type=CredentialTypes.GIT,
        setting_type=SettingType.USER,
        is_global=False,
        default=False,
        credential_values=[
            CredentialValues(key="url", value=url),
            CredentialValues(key="auth_type", value="pat"),
            CredentialValues(key="token", value=token),
        ],
    )


def _row_matches(row: Settings, key: str, value) -> bool:
    key = str(getattr(key, "value", key)).replace(".keyword", "")
    if key == "credential_values.key":
        return any(cv.key == value for cv in row.credential_values)
    if key == "credential_values.value":
        return any(cv.value == value for cv in row.credential_values)
    return getattr(row, key) == value


class _Store:
    """In-memory stand-in for ``Settings.get_by_fields``, first match in stored order, like ``.first()``."""

    def __init__(self, rows: list[Settings]):
        self.rows = rows
        self.queries: list[dict] = []

    def get_by_fields(self, fields: dict):
        self.queries.append(dict(fields))
        for row in self.rows:
            if all(_row_matches(row, key, value) for key, value in fields.items()):
                return row
        return None

    def get_by_id(self, setting_id: str):
        return next((row for row in self.rows if row.id == setting_id), None)


def _assistant(store: _Store, pin: str, contexts: list[str]):
    """An assistant with a Git toolkit (create_file tool) pinned as ``pin`` says, and the given datasources."""
    github_row, gitlab_row = store.get_by_id(GITHUB_ID), store.get_by_id(GITLAB_ID)
    toolkit_settings = {"github_on_toolkit": github_row, "gitlab_on_toolkit": gitlab_row}.get(pin)
    tool_settings = github_row if pin == "github_on_tool" else None
    return SimpleNamespace(
        id=ASSISTANT_ID,
        name="two-datasources",
        project=PROJECT,
        is_global=False,
        created_by=None,
        toolkits=[
            ToolKitDetails(
                toolkit=ToolSet.GIT.value,
                tools=[ToolDetails(name="create_file", description="create", settings=tool_settings)],
                settings=toolkit_settings,
            )
        ],
        context=[SimpleNamespace(context_type=ContextType.CODE, name=REPOS[key].name) for key in contexts],
    )


@contextmanager
def _world(
    *, github_url: str, gitlab_url: str, pin: str = "none", contexts: list[str] | None = None, gitlab_row: bool = True
):
    """Patch the persistence and assistant lookups; yield (store, assistant). ``gitlab_row=False``: no GitLab row."""
    rows = [_git_setting(GITHUB_ID, github_url, GITHUB_TOKEN)]
    if gitlab_row:
        rows.append(_git_setting(GITLAB_ID, gitlab_url, GITLAB_TOKEN))
    store = _Store(rows)
    assistant = _assistant(store, pin, contexts or ["github", "gitlab"])
    with ExitStack() as stack:
        stack.enter_context(
            patch("codemie.rest_api.models.settings.Settings.get_by_fields", side_effect=store.get_by_fields)
        )
        stack.enter_context(
            patch(
                "codemie.service.settings.settings_util.search_settings_by_id",
                side_effect=lambda setting_id: store.get_by_id(setting_id),
            )
        )
        stack.enter_context(patch("codemie.service.settings.settings_handler.search_assistant", return_value=assistant))
        stack.enter_context(
            patch(
                "codemie.service.settings.settings_handler.assistant_user_mapping_service.get_mapping",
                return_value=None,
            )
        )
        stack.enter_context(patch.object(SettingsService, "_decrypt_credentials"))
        yield store, assistant


def _lookup(which: str) -> tuple[str, str]:
    """What ``get_git_tools_with_creds`` asks for: repo link, assistant id, tool_config=None. Returns (url, token)."""
    creds = SettingsService.get_git_creds(
        user_id=USER_ID, project_name=PROJECT, repo_link=REPOS[which].link, assistant_id=ASSISTANT_ID, tool_config=None
    )
    return creds.url, creds.token


def _owner(token: str) -> str:
    """Name the integration a token belongs to: github, gitlab or none (empty credentials)."""
    return {GITHUB_TOKEN: "github", GITLAB_TOKEN: "gitlab"}.get(token, "none")


def _lookup_owners(order: list[str]) -> dict[str, str]:
    """Run the per-datasource lookups in datasource order; return which integration each repo got."""
    owners: dict[str, str] = {}
    for which in order:
        owners[which] = _owner(_lookup(which)[1])
    return owners


@contextmanager
def _toolkit_build_patches():
    """Everything ``get_git_tools_with_creds`` touches outside the credential lookup. ``GitCredentials`` runs real."""

    def repo_for(code_fields: CodeFields):
        spec = next(r for r in REPOS.values() if r.name == code_fields.repo_name)
        repo = MagicMock()
        repo.link, repo.branch = spec.link, "main"
        repo.get_type.return_value = spec.repo_type
        return repo

    code_toolkit = MagicMock()
    code_toolkit._tool_name.side_effect = lambda tool, cf: f"{tool.name}_{cf.repo_name}"
    code_toolkit._tool_description.side_effect = lambda tool, cf, is_react: tool.description
    with ExitStack() as stack:
        stack.enter_context(
            patch("codemie.service.tools.toolkit_settings_service.get_indexed_repo", side_effect=repo_for)
        )
        stack.enter_context(
            patch(
                "codemie.service.tools.toolkit_settings_service.get_llm_by_credentials",
                return_value=FakeListChatModel(responses=["ok"]),
            )
        )
        stack.enter_context(patch("codemie.service.tools.toolkit_settings_service.CodeToolkit", code_toolkit))
        stack.enter_context(
            patch(
                "codemie_tools.git.github.github_toolkit.init_github_api_wrapper",
                return_value=MagicMock(spec=CustomGitHubAPIWrapper),
            )
        )
        stack.enter_context(
            patch(
                "codemie_tools.git.gitlab.gitlab_toolkit.init_gitlab_api_wrapper",
                return_value=MagicMock(spec=CustomGitLabAPIWrapper),
            )
        )
        yield


def _build(which: str) -> tuple[str, str]:
    """Build the datasource Git toolkit. Returns ("built", owner of the token on the first tool) or ("raises", text)."""
    code_fields = CodeFields(app_name=PROJECT, repo_name=REPOS[which].name, index_type="code")
    try:
        tools = ToolkitSettingService.get_git_tools_with_creds(
            code_fields=code_fields,
            project_name=PROJECT,
            user_id=USER_ID,
            llm_model="gpt",
            request_uuid="req-1",
            assistant_id=ASSISTANT_ID,
        )
    except Exception as exc:  # noqa: BLE001 - the observed outcome is the point
        return "raises", str(exc)
    return "built", _owner(tools[0].credentials.token)


def _expected_owner(which: str, github_shape: str, gitlab_shape: str, pin: str) -> str:
    """Which integration a repo's lookup resolves to: a pin on the repo's own host, else the stored url match.

    The unpinned lookup matches the stored url by exact string, then by bare domain; a trailing slash in the
    stored url matches neither pass, so it resolves to nothing ("none", the empty Credentials).
    """
    pinned_owner = {"github_on_toolkit": "github", "github_on_tool": "github", "gitlab_on_toolkit": "gitlab"}.get(pin)
    if pinned_owner == which:
        return which
    shape = github_shape if which == "github" else gitlab_shape
    return which if shape == "bare" else "none"


LOOKUP_CASES = [
    pytest.param(gh, gl, pin, id=f"github-url-{gh}__gitlab-url-{gl}__pin-{pin}")
    for gh in ("bare", "slash")
    for gl in ("bare", "slash")
    for pin in PINS
]


class TestCredentialLookup:
    """``SettingsService.get_git_creds`` over two stored Git rows: what each datasource repo resolves to."""

    @pytest.mark.parametrize(("github_shape", "gitlab_shape", "pin"), LOOKUP_CASES)
    @pytest.mark.parametrize("order", ORDERS)
    def test_lookup_outcome(self, order, github_shape, gitlab_shape, pin):
        """Every stored-url shape and pin, in both datasource orders: a pin answers only for its own host."""
        with _world(github_url=GITHUB_URLS[github_shape], gitlab_url=GITLAB_URLS[gitlab_shape], pin=pin):
            owners = _lookup_owners(ORDERS[order])

        assert owners == {w: _expected_owner(w, github_shape, gitlab_shape, pin) for w in ("github", "gitlab")}

    @pytest.mark.parametrize(("github_shape", "gitlab_shape", "pin"), LOOKUP_CASES)
    def test_lookup_does_not_depend_on_datasource_order(self, github_shape, gitlab_shape, pin):
        """Order of the datasources alone changes nothing at the lookup: it keeps no state between repos."""
        results = {}
        for order, sequence in ORDERS.items():
            with _world(github_url=GITHUB_URLS[github_shape], gitlab_url=GITLAB_URLS[gitlab_shape], pin=pin):
                results[order] = _lookup_owners(sequence)

        assert results["github_first"] == results["gitlab_first"]

    @pytest.mark.parametrize("order", ORDERS)
    def test_unpinned_lookup_by_stored_url_shape(self, order, caplog):
        """Unpinned, a stored url with a trailing slash resolves to nothing; the bare shape resolves."""
        with _world(github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["slash"]) as (store, _):
            owners = _lookup_owners(ORDERS[order])

        # GitHub (bare) matches in the root-domain pass; GitLab (slashed) matches in neither pass.
        assert owners == {"github": "github", "gitlab": "none"}
        urls_asked = _urls_asked(store)
        assert GITLAB_LINK in urls_asked  # exact pass
        assert "https://gitbud.epam.com" in urls_asked  # root-domain pass, no trailing slash

    @pytest.mark.parametrize("pin", ["github_on_toolkit", "github_on_tool"])
    @pytest.mark.parametrize("order", ORDERS)
    def test_each_datasource_uses_its_own_integration_when_github_is_pinned(self, order, pin):
        """Scenario (a): the GitHub pin answers the GitHub repo only; the GitLab repo gets the GitLab integration."""
        with _world(github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"], pin=pin):
            creds = {which: _lookup(which) for which in ORDERS[order]}

        assert creds["github"] == (GITHUB_URLS["bare"], GITHUB_TOKEN)
        assert creds["gitlab"] == (GITLAB_URLS["bare"], GITLAB_TOKEN)

    @pytest.mark.parametrize("order", ORDERS)
    def test_a_pin_for_another_host_with_no_matching_integration_returns_no_credentials(self, order):
        """Only GitHub is pinned and no GitLab integration exists: the GitLab repo gets nothing, not the GitHub token."""
        with _world(
            github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"], pin="github_on_toolkit", gitlab_row=False
        ):
            creds = {which: _lookup(which) for which in ORDERS[order]}

        assert creds["github"] == (GITHUB_URLS["bare"], GITHUB_TOKEN)
        assert creds["gitlab"] == ("", "")

    @pytest.mark.parametrize("order", ORDERS)
    def test_a_pin_on_the_repos_own_host_wins_over_an_earlier_pin_for_another_host(self, order):
        """The first pinned entry is for another host; the later pin on the repo's host is the one used."""
        with _world(github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"]) as (store, assistant):
            assistant.toolkits[0].tools = [
                ToolDetails(name="create_file", description="c", settings=store.get_by_id(GITHUB_ID)),
                ToolDetails(name="create_branch", description="b", settings=store.get_by_id(GITLAB_ID)),
            ]
            creds = {which: _lookup(which) for which in ORDERS[order]}

        assert creds["github"] == (GITHUB_URLS["bare"], GITHUB_TOKEN)
        assert creds["gitlab"] == (GITLAB_URLS["bare"], GITLAB_TOKEN)

    @pytest.mark.parametrize("shape", ["slash", "bare"])
    def test_a_pin_is_accepted_whatever_its_stored_url_shape(self, shape):
        """The gate compares hosts: a pinned url with a trailing slash still answers for a repo on that host."""
        with _world(github_url=GITHUB_URLS[shape], gitlab_url=GITLAB_URLS["bare"], pin="github_on_toolkit"):
            assert _lookup("github") == (GITHUB_URLS[shape], GITHUB_TOKEN)

    def test_debug_line_names_the_repo_link_for_both_passes(self):
        """The ``Retrieve git creds for ...`` DEBUG line (settings.py:885) is what the user must send."""
        records: list[str] = []

        class _Collect(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        handler = _Collect(level=logging.DEBUG)
        previous_level = codemie_logger.level
        codemie_logger.addHandler(handler)
        codemie_logger.setLevel(logging.DEBUG)
        try:
            with _world(github_url=GITHUB_URLS["slash"], gitlab_url=GITLAB_URLS["slash"]):
                _lookup("gitlab")
        finally:
            codemie_logger.removeHandler(handler)
            codemie_logger.setLevel(previous_level)

        lines = [line for line in records if line.startswith("Retrieve git creds for ")]
        assert len(lines) == 2
        assert lines[0].startswith(f"Retrieve git creds for {GITLAB_LINK}.")
        assert lines[1].startswith("Retrieve git creds for https://gitbud.epam.com.")


def _urls_asked(store: _Store) -> list[str]:
    """The repo links and root domains the lookup searched for, in query order, without repeats."""
    asked: list[str] = []
    for query in store.queries:
        for key, value in query.items():
            if str(getattr(key, "value", key)) == "credential_values.value.keyword" and value not in asked:
                asked.append(value)
    return asked


class TestToolkitBuild:
    """``ToolkitSettingService.get_git_tools_with_creds`` for each datasource repo (real ``GitCredentials``)."""

    @pytest.mark.parametrize("pin", ["github_on_toolkit", "github_on_tool"])
    @pytest.mark.parametrize("order", ORDERS)
    def test_pinned_github_no_longer_reaches_the_gitlab_toolkit(self, order, pin):
        """The GitHub pin builds the GitHub toolkit only; the GitLab toolkit gets the GitLab token."""
        with _world(github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"], pin=pin):
            with _toolkit_build_patches():
                outcomes = {which: _build(which) for which in ORDERS[order]}

        assert outcomes == {"github": ("built", "github"), "gitlab": ("built", "gitlab")}

    @pytest.mark.parametrize("order", ORDERS)
    def test_pinned_github_without_a_gitlab_integration_fails_the_gitlab_build_not_the_github_one(self, order):
        with _world(
            github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"], pin="github_on_toolkit", gitlab_row=False
        ):
            with _toolkit_build_patches():
                outcomes = {which: _build(which) for which in ORDERS[order]}

        assert outcomes["github"] == ("built", "github")
        assert outcomes["gitlab"][0] == "raises"
        assert "Token is required for gitlab authentication" in outcomes["gitlab"][1]

    @pytest.mark.parametrize("order", ORDERS)
    def test_unpinned_slashed_urls_github_builds_gitlab_raises(self, order):
        """No row resolves. Empty credentials: the GitHub toolkit builds (token "" is not None), GitLab raises."""
        with _world(github_url=GITHUB_URLS["slash"], gitlab_url=GITLAB_URLS["slash"]):
            with _toolkit_build_patches():
                outcomes = {which: _build(which) for which in ORDERS[order]}

        assert outcomes["github"] == ("built", "none")
        assert outcomes["gitlab"][0] == "raises"
        assert "Token is required for gitlab authentication" in outcomes["gitlab"][1]

    @pytest.mark.parametrize("order", ORDERS)
    def test_unpinned_bare_urls_build_both_with_their_own_token(self, order):
        with _world(github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"]):
            with _toolkit_build_patches():
                outcomes = {which: _build(which) for which in ORDERS[order]}

        assert outcomes == {"github": ("built", "github"), "gitlab": ("built", "gitlab")}


BOTH_DATASOURCES_TOOLS = ["create_file_codemie", "create_file_docs", "read_file_codemie", "read_file_docs"]


class TestDatasourceLoop:
    """``ToolkitService.add_context_tools`` over two CODE contexts, with the code-index tools stubbed."""

    @staticmethod
    def _run(contexts: list[str], **world):
        calls: list[str] = []

        def add_code_tools(tools, context, assistant, request, is_react, exclude_extra_context_tools, **_):
            calls.append(context.name)
            tools.append(SimpleNamespace(name=f"read_file_{context.name}", metadata=None))

        def code_fields(assistant, context, **_):
            return CodeFields(app_name=PROJECT, repo_name=context.name, index_type="code")

        with _world(contexts=contexts, **world) as (_, assistant):
            with (
                _toolkit_build_patches(),
                patch.object(ToolkitService, "_ensure_context_retrieval_available"),
                patch.object(ToolkitService, "_add_code_tools", side_effect=add_code_tools),
                patch.object(ToolkitService, "_get_code_fields", side_effect=code_fields),
            ):
                error = None
                tools: list = []
                try:
                    tools = ToolkitService.add_context_tools(
                        assistant,
                        MagicMock(conversation_id=None, context_override=None),
                        "gpt",
                        SimpleNamespace(id=USER_ID),
                        "req-1",
                        True,
                    )
                except Exception as exc:  # noqa: BLE001 - observed outcome
                    error = exc
        return calls, [t.name for t in tools], error

    def test_loop_builds_the_same_git_tools_in_either_order(self):
        """Pinned or not, the tool set per datasource does not depend on which came first."""
        for pin in PINS:
            results = {}
            for order, sequence in ORDERS.items():
                calls, names, error = self._run(
                    sequence, github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"], pin=pin
                )
                assert error is None
                assert calls == [REPOS[k].name for k in sequence]
                results[order] = sorted(names)
            assert results["github_first"] == results["gitlab_first"], pin
            assert results["github_first"] == BOTH_DATASOURCES_TOOLS

    def test_read_file_tool_carries_no_git_credentials(self):
        """The code index read tool holds a datasource name and index info only; no Git credential or config."""
        assert set(ReadFileFromStorageTool.model_fields) & {"credentials", "git_creds", "token", "config"} == set()
        assert {"code_fields", "index_info"} <= set(ReadFileFromStorageTool.model_fields)


# The user's scenarios: datasource order and pin per scenario.
USER_SCENARIOS = {
    "a_github_first_github_pinned": ("github_first", "github_on_toolkit"),
    "b_github_first_nothing_pinned": ("github_first", "none"),
    "c_gitlab_first_nothing_pinned": ("gitlab_first", "none"),
    "c_gitlab_first_github_pinned": ("gitlab_first", "github_on_toolkit"),
}


class TestUserScenarios:
    """Scenarios (a), (b), (c) with the user's urls: both datasources end up with their tools and own integration."""

    @pytest.mark.parametrize("scenario", USER_SCENARIOS)
    def test_both_datasources_have_their_tools(self, scenario):
        order, pin = USER_SCENARIOS[scenario]

        calls, names, error = TestDatasourceLoop._run(
            ORDERS[order], github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"], pin=pin
        )

        assert error is None
        assert calls == [REPOS[k].name for k in ORDERS[order]]
        assert sorted(names) == BOTH_DATASOURCES_TOOLS

    @pytest.mark.parametrize("scenario", USER_SCENARIOS)
    def test_each_datasources_git_toolkit_is_built_with_its_own_integration(self, scenario):
        order, pin = USER_SCENARIOS[scenario]

        with _world(github_url=GITHUB_URLS["bare"], gitlab_url=GITLAB_URLS["bare"], pin=pin):
            with _toolkit_build_patches():
                outcomes = {which: _build(which) for which in ORDERS[order]}

        assert outcomes == {"github": ("built", "github"), "gitlab": ("built", "gitlab")}
