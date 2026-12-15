# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""Curated Git tools resolve the repository per call when built with a RepoWrapperPool."""

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie_tools.git.bitbucket import bitbucket_openai_tools as bitbucket
from codemie_tools.git.github import github_openai_tools as github
from codemie_tools.git.github.custom_github_api_wrapper import CustomGitHubAPIWrapper
from codemie_tools.git.gitlab import gitlab_openai_tools as gitlab
from codemie_tools.git.repo_scope import BranchArg, RepoWrapperPool
from codemie_tools.git.utils import TYPE_BITBUCKET, TYPE_GITHUB, TYPE_GITLAB, GitCredentials

REPO = "https://github.com/org/repo"
GITHUB_TOOLKIT = "codemie_tools.git.github.github_toolkit.CustomGitHubToolkit.get_toolkit"


def _placeholder_creds(url="https://github.com", repo_type=TYPE_GITHUB):
    return GitCredentials(repo_link=url, token="t", repo_type=repo_type)


def _toolkit_for(wrapper, repo_link=REPO, repo_type=TYPE_GITHUB):
    toolkit = MagicMock()
    toolkit.api_wrapper = wrapper
    toolkit.git_creds = GitCredentials(repo_link=repo_link, token="t", base_branch="main", repo_type=repo_type)
    return toolkit


@pytest.fixture
def github_pool():
    wrapper = MagicMock(active_branch="main", github_base_branch="main")
    wrapper.create_branch.return_value = "created"
    wrapper.create_file.return_value = "file created"
    pool = RepoWrapperPool(
        TYPE_GITHUB, "https://github.com", MagicMock(return_value={"token": "t", "url": "https://github.com"})
    )
    with patch(GITHUB_TOOLKIT, return_value=_toolkit_for(wrapper)) as get_toolkit:
        yield pool, wrapper, get_toolkit


def _per_call(tool_cls, pool, **extra):
    return tool_cls(api_wrapper=None, credentials=_placeholder_creds(), repo_pool=pool, **extra)


class TestGitHubPerCall:
    def test_schema_gains_repo_link_and_branch(self, github_pool):
        pool, _, _ = github_pool
        fields = _per_call(github.CreateFileTool, pool).args_schema.model_fields
        assert {"repo_link", "branch", "file_path", "file_contents", "commit_message"} <= set(fields)
        assert fields["repo_link"].is_required() and not fields["branch"].is_required()

    def test_explicit_branch_becomes_active_before_acting(self, github_pool):
        pool, wrapper, _ = github_pool
        seen = {}
        wrapper.create_file.side_effect = lambda *a, **k: seen.setdefault("branch", wrapper.active_branch)
        _per_call(github.CreateFileTool, pool).run(
            {"repo_link": REPO, "branch": "dev", "file_path": "a", "file_contents": "x", "commit_message": "m"}
        )
        assert seen["branch"] == "dev"

    def test_pull_request_head_is_the_active_branch(self, github_pool):
        pool, wrapper, _ = github_pool
        _per_call(github.CreatePRTool, pool).run(
            {"repo_link": REPO, "branch": "feat", "pr_title": "t", "pr_body": "b", "base_branch": "main"}
        )
        assert wrapper.github_repo_instance.create_pull.call_args.kwargs["head"] == "feat"

    def test_host_mismatch_is_reported_to_the_agent(self, github_pool):
        pool, wrapper, get_toolkit = github_pool
        result = _per_call(github.ListBranchesTool, pool).run({"repo_link": "https://evil.example/o/r"})
        assert "does not match" in result
        get_toolkit.assert_not_called()
        wrapper.list_branches_in_repo.assert_not_called()

    def test_direct_execute_binds_the_repository(self, github_pool):
        """Workflow tool nodes and standalone invoke call execute(**tool_args), not run()."""
        pool, wrapper, _ = github_pool
        wrapper.create_file.side_effect = lambda *_: f"file created on {wrapper.active_branch}"
        tool = _per_call(github.CreateFileTool, pool)
        result = tool.execute(repo_link=REPO, branch="dev", file_path="a", file_contents="x", commit_message="m")
        assert result == "file created on dev"
        assert wrapper.active_branch == "main"

    def test_direct_execute_without_repo_link_asks_for_it(self, github_pool):
        pool, _, _ = github_pool
        with pytest.raises(ToolException, match="repo_link is required"):
            _per_call(github.ListBranchesTool, pool).execute()

    def test_repository_is_held_while_the_tool_works(self, github_pool):
        """CR-002: another call cannot switch the branch while this tool is committing."""
        import threading

        pool, wrapper, _ = github_pool
        other_bound = threading.Event()

        def create_file(*_args, **_kwargs):
            threading.Thread(
                target=lambda: (pool.get(REPO, "main", branch_arg=BranchArg.WORK), other_bound.set()), daemon=True
            ).start()
            assert not other_bound.wait(0.3)
            return wrapper.active_branch

        wrapper.create_file.side_effect = create_file
        result = _per_call(github.CreateFileTool, pool).execute(
            repo_link=REPO, branch="feature", file_path="a", file_contents="x", commit_message="m"
        )
        assert result == "feature"
        assert other_bound.wait(5)


class TestRepoLinkSecretsStayOutOfLogs:
    SECRET_LINK = "https://user:s3cret@github.com/org/repo?private_token=s3cret"

    def _run_and_capture(self, tool, tool_input):
        with patch("codemie_tools.base.codemie_tool.logger") as logger:
            try:
                outcome = str(tool.run(tool_input))
            except ToolException as error:
                outcome = str(error)
        logged = " ".join(str(call) for call in logger.mock_calls)
        return outcome, logged

    def test_failed_call_logs_the_link_without_credentials_or_query(self, github_pool):
        pool, _, _ = github_pool
        outcome, logged = self._run_and_capture(
            _per_call(github.CreateFileTool, pool),
            {"repo_link": self.SECRET_LINK, "file_path": "a", "file_contents": "x", "commit_message": "m"},
        )
        assert "s3cret" not in outcome
        assert "s3cret" not in logged
        assert "https://github.com/org/repo" in logged

    def test_invalid_input_logs_the_link_without_credentials_or_query(self, github_pool):
        pool, _, _ = github_pool
        outcome, logged = self._run_and_capture(
            _per_call(github.CreateFileTool, pool), {"repo_link": self.SECRET_LINK, "file_path": "a"}
        )
        assert "s3cret" not in outcome
        assert "s3cret" not in logged
        assert "https://github.com/org/repo" in logged

    @pytest.mark.parametrize(
        "tool_input",
        [
            {"file_path": "a", "repo_link": "https://github.com/org/repo?private_token=" + "x" * 40 + "s3cret"},
            {
                "repo_link": "https:u:s3cret@github.com/org/repo",
                "file_path": "a",
                "file_contents": "x",
                "commit_message": "m",
            },
            '{"repo_link": "https://u:s3cret@github.com/org/repo"}',
        ],
        ids=["link last in invalid input", "link without slashes", "string input"],
    )
    def test_rejected_input_never_logs_the_secret(self, github_pool, tool_input):
        pool, _, _ = github_pool
        _, logged = self._run_and_capture(_per_call(github.CreateFileTool, pool), tool_input)
        assert "s3cret" not in logged


class TestDataSourcePathUnchanged:
    def test_bound_tool_keeps_original_schema(self):
        tool = github.CreateFileTool(
            api_wrapper=MagicMock(spec=CustomGitHubAPIWrapper), credentials=_placeholder_creds()
        )
        assert tool.args_schema is github.CreateFileInput
        assert "repo_link" not in tool.args_schema.model_fields

    def test_bound_tool_uses_its_wrapper(self):
        wrapper = MagicMock(spec=CustomGitHubAPIWrapper)
        wrapper.create_file.return_value = "ok"
        tool = github.CreateFileTool(api_wrapper=wrapper, credentials=_placeholder_creds())
        assert tool.run({"file_path": "a", "file_contents": "x", "commit_message": "m"}) == "ok"


def test_gitlab_per_call_sets_wrapper_and_branch():
    wrapper = MagicMock(gitlab_branch="main")
    wrapper.create_file.side_effect = lambda *_: f"ok on {wrapper.gitlab_branch}"
    pool = RepoWrapperPool(
        TYPE_GITLAB, "https://gitlab.com", MagicMock(return_value={"token": "t", "url": "https://gitlab.com"})
    )
    creds = _placeholder_creds("https://gitlab.com", TYPE_GITLAB)
    toolkit = _toolkit_for(wrapper, "https://gitlab.com/g/r", TYPE_GITLAB)
    with patch("codemie_tools.git.gitlab.gitlab_toolkit.CustomGitLabToolkit.get_toolkit", return_value=toolkit):
        tool = gitlab.CreateFileTool(api_wrapper=None, credentials=creds, repo_pool=pool)
        result = tool.run(
            {
                "repo_link": "https://gitlab.com/g/r",
                "branch": "dev",
                "file_path": "a",
                "file_contents": "x",
                "commit_message": "m",
            }
        )
    assert result == "ok on dev"
    assert wrapper.gitlab_branch == "main"


def test_bitbucket_per_call_binds_repo_wrapper():
    wrapper = MagicMock(base_branch="main", active_branch="main")
    wrapper.branches.create.return_value = MagicMock()
    wrapper.branches.create.return_value.name = "feat"
    pool = RepoWrapperPool(
        TYPE_BITBUCKET, "https://bitbucket.org", MagicMock(return_value={"token": "t", "url": "https://bitbucket.org"})
    )
    creds = _placeholder_creds("https://bitbucket.org", TYPE_BITBUCKET)
    toolkit = _toolkit_for(wrapper, "https://bitbucket.org/p/r", TYPE_BITBUCKET)
    with patch(
        "codemie_tools.git.bitbucket.bitbucket_toolkit.CustomBitbucketToolkit.get_toolkit", return_value=toolkit
    ):
        tool = bitbucket.CreateBitbucketBranchTool(repo_wrapper=None, credentials=creds, repo_pool=pool)
        result = tool.run({"repo_link": "https://bitbucket.org/p/r", "branch": "develop", "branch_name": "feat"})
    assert "created successfully" in result
    # CR-008: the call's branch is bound as the base the new branch is cut from ...
    assert wrapper.branches.create.call_args.kwargs["commit"] == "develop"
    assert wrapper.branches.create.call_args.kwargs["name"] == "feat"
    # ... and the cached wrapper's base branch is restored afterwards.
    assert wrapper.base_branch == "main"
    # ... the created branch is remembered by the pool, not left on the shared wrapper.
    assert wrapper.active_branch == "main"
    assert pool._last_branch["https://bitbucket.org/p/r"] == "feat"


PROVIDER_URLS = {
    TYPE_GITHUB: "https://github.com",
    TYPE_GITLAB: "https://gitlab.com",
    TYPE_BITBUCKET: "https://bitbucket.org",
}
WORK_TOOLS = ("create_file", "update_file", "update_file_diff", "delete_file")
BRANCHLESS_TOOLS = ("list_branches_in_repo", "get_pr_changes", "create_pr_change_comment", "set_active_branch")


def _per_call_tools(provider):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from codemie_tools.git.toolkit import GitToolkit

    url = PROVIDER_URLS[provider]
    pool = RepoWrapperPool(provider, url, MagicMock(return_value={"token": "t", "url": url}))
    toolkit = GitToolkit.get_per_call_toolkit(
        configs={"token": "t", "url": url, "repo_link": url}, repo_pool=pool, llm_model=FakeListChatModel(responses=[])
    )
    return {tool.name: tool for tool in toolkit.get_tools()}


PROVIDERS = pytest.mark.parametrize("provider", [TYPE_GITHUB, TYPE_GITLAB, TYPE_BITBUCKET])


@PROVIDERS
def test_branch_optional_on_work_tools(provider):
    tools = _per_call_tools(provider)
    checked = [name for name in WORK_TOOLS if name in tools]
    assert checked
    for name in checked:
        fields = tools[name].args_schema.model_fields
        assert fields["repo_link"].is_required(), name
        assert not fields["branch"].is_required(), name  # optional after create_branch / set_active_branch


@PROVIDERS
def test_branch_absent_on_branchless_tools(provider):
    tools = _per_call_tools(provider)
    checked = [name for name in BRANCHLESS_TOOLS if name in tools]
    assert "list_branches_in_repo" in checked
    for name in checked:
        fields = tools[name].args_schema.model_fields
        assert fields["repo_link"].is_required(), name
        assert "branch" not in fields, name


@PROVIDERS
def test_create_branch_base_is_optional(provider):
    fields = _per_call_tools(provider)["create_branch"].args_schema.model_fields
    assert fields["branch_name"].is_required()
    assert not fields["branch"].is_required()
    assert "default branch" in fields["branch"].description.lower()


@PROVIDERS
def test_create_pr_source_and_target_are_optional(provider):
    fields = _per_call_tools(provider)["create_pull_request"].args_schema.model_fields
    assert not fields["branch"].is_required() and not fields["base_branch"].is_required()
    assert "source" in fields["branch"].description.lower()
    assert "merge into" in fields["base_branch"].description.lower()
    assert "source_branch" not in fields


def test_descriptions_point_to_instructions():
    from codemie_tools.git.repo_scope import REPO_LINK_REQUIRED_MESSAGE

    fields = _per_call_tools(TYPE_GITHUB)["create_file"].args_schema.model_fields
    for text in (fields["repo_link"].description, fields["branch"].description, REPO_LINK_REQUIRED_MESSAGE):
        assert "assistant instructions" in text
        assert "ask the user" not in text.lower()


def test_tool_run_with_no_arguments_reports_missing_repo_link_unmasked(github_pool):
    """AC6: even a call so malformed it supplies no arguments at all survives the sanitizer unmasked."""
    from codemie_tools.base.utils import sanitize_string

    pool, _wrapper, get_toolkit = github_pool
    output = str(_per_call(github.ListBranchesTool, pool).run({}))
    assert sanitize_string(output) == output
    get_toolkit.assert_not_called()


def test_created_branch_is_used_by_the_next_calls(github_pool):
    """create_branch, then create_file and create_pull_request without naming a branch."""
    pool, wrapper, _ = github_pool
    wrapper.github_repo_instance.default_branch = "main"
    wrapper.github_repo_instance.get_branch.return_value.commit.sha = "abc"
    _per_call(github.CreateGithubBranchTool, pool).run({"repo_link": REPO, "branch_name": "feat"})
    seen = {}
    wrapper.create_file.side_effect = lambda *a, **k: seen.setdefault("branch", wrapper.active_branch)
    _per_call(github.CreateFileTool, pool).run(
        {"repo_link": REPO, "file_path": "a", "file_contents": "x", "commit_message": "m"}
    )
    _per_call(github.CreatePRTool, pool).run({"repo_link": REPO, "pr_title": "t", "pr_body": "b"})
    pull = wrapper.github_repo_instance.create_pull.call_args.kwargs
    assert seen["branch"] == "feat"
    assert (pull["head"], pull["base"]) == ("feat", "main")
