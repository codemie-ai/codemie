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

"""Per-call repository scope for curated Git tools: validation, credentials, wrapper pool."""

import re
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie_tools.git.repo_scope import (
    AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE,
    BRANCH_REQUIRED_MESSAGE,
    REPO_LINK_REQUIRED_MESSAGE,
    BranchArg,
    RepoWrapperPool,
    validate_repo_link,
)
from codemie_tools.git.utils import TYPE_BITBUCKET, TYPE_GITHUB, TYPE_GITLAB, GitCredentials

GITHUB = "https://github.com"
GITHUB_TOOLKIT = "codemie_tools.git.github.github_toolkit.CustomGitHubToolkit.get_toolkit"
GITLAB_TOOLKIT = "codemie_tools.git.gitlab.gitlab_toolkit.CustomGitLabToolkit.get_toolkit"

REPO = "https://github.com/o/r"


class TestValidateRepoLink:
    @pytest.mark.parametrize(
        "link",
        [
            "ftp://user:s3cret@github.com/o/r",
            "https://u:s3cret@github.com:bad/o/r",
            "https://github.com/o?token=s3cret",
        ],
    )
    def test_error_never_quotes_secrets_from_the_link(self, link):
        with pytest.raises(ToolException) as exc:
            validate_repo_link(link, GITHUB, TYPE_GITHUB)
        assert "s3cret" not in str(exc.value)

    def test_unparseable_link_error_and_its_traceback_carry_no_secret(self):
        # NFKC turns the fullwidth "#" into "#", so urlparse rejects the host and quotes it whole.
        with pytest.raises(ToolException, match="not a repository URL") as exc:
            validate_repo_link("https://user:s3cret@gith\uff03ub.com/o/r", GITHUB, TYPE_GITHUB)
        assert "s3cret" not in str(exc.value)
        # The urlparse error quotes the secret, so it must not be chained into logged tracebacks.
        assert exc.value.__cause__ is None and exc.value.__suppress_context__

    @pytest.mark.parametrize(
        "link",
        [
            "https://github.com/org/repo",
            "https://github.com/org/repo/",
            "https://github.com/org/repo.git",
            "https://GitHub.com/org/repo",
            "  https://github.com/org/repo  ",
            "https://www.github.com/org/repo",
        ],
    )
    def test_variants_normalize_to_one_link(self, link):
        assert validate_repo_link(link, GITHUB, TYPE_GITHUB) == "https://github.com/org/repo"

    def test_api_host_integration_matches_web_host(self):
        assert validate_repo_link("https://github.com/o/r", "https://api.github.com", TYPE_GITHUB)

    def test_self_hosted_gitlab_nested_group(self):
        link = "https://gitlab.example.com/group/sub/repo"
        assert validate_repo_link(link, "https://gitlab.example.com", TYPE_GITLAB) == link

    def test_host_mismatch_names_both_hosts(self):
        with pytest.raises(ToolException) as exc:
            validate_repo_link("https://evil.example/o/r", GITHUB, TYPE_GITHUB)
        assert "evil.example" in str(exc.value) and "github.com" in str(exc.value)

    @pytest.mark.parametrize("link", ["", "   ", None])
    def test_missing_link_asks_for_repository(self, link):
        with pytest.raises(ToolException, match="repo_link is required"):
            validate_repo_link(link, GITHUB, TYPE_GITHUB)

    @pytest.mark.parametrize("link", ["git@github.com:o/r.git", "ftp://github.com/o/r", "github.com/o/r"])
    def test_non_http_link_names_supported_providers(self, link):
        with pytest.raises(ToolException, match="GitHub, GitLab or Bitbucket"):
            validate_repo_link(link, GITHUB, TYPE_GITHUB)

    @pytest.mark.parametrize(
        "link", ["https://dev.azure.com/org/project/_git/repo", "https://org.visualstudio.com/p/_git/r"]
    )
    def test_azure_devops_needs_data_source(self, link):
        with pytest.raises(ToolException, match="Azure DevOps Repos still needs a Code data source"):
            validate_repo_link(link, GITHUB, TYPE_GITHUB)

    def test_missing_owner_or_repo(self):
        with pytest.raises(ToolException, match="owner and repository"):
            validate_repo_link("https://github.com/org", GITHUB, TYPE_GITHUB)

    def test_embedded_credentials_rejected(self):
        with pytest.raises(ToolException, match="credentials"):
            validate_repo_link("https://user:tok@github.com/o/r", GITHUB, TYPE_GITHUB)


def _toolkit(branch="main"):
    creds = GitCredentials(repo_link="https://github.com/o/r", token="t", base_branch=branch, repo_type=TYPE_GITHUB)
    toolkit = MagicMock()
    toolkit.git_creds = creds
    toolkit.api_wrapper = MagicMock(active_branch=branch, github_base_branch=branch)
    return toolkit


def _pool(provider=TYPE_GITHUB, url=GITHUB, resolver=None):
    return RepoWrapperPool(provider, url, resolver or MagicMock(return_value={"token": "t", "url": url}))


class TestRepoWrapperPool:
    def test_host_mismatch_never_resolves_credentials_or_builds_a_client(self):
        resolver = MagicMock()
        pool = _pool(resolver=resolver)
        with patch(GITHUB_TOOLKIT) as get_toolkit, pytest.raises(ToolException):
            pool.get("https://evil.example/o/r", None, branch_arg=BranchArg.NONE)
        resolver.assert_not_called()
        get_toolkit.assert_not_called()

    def test_builds_once_per_repository(self):
        resolver = MagicMock(return_value={"token": "t", "url": GITHUB})
        pool = _pool(resolver=resolver)
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()) as get_toolkit:
            first = pool.get("https://github.com/o/r", None, branch_arg=BranchArg.NONE)
            second = pool.get("https://github.com/o/r.git/", None, branch_arg=BranchArg.NONE)
        assert first[0] is second[0]
        get_toolkit.assert_called_once()
        resolver.assert_called_once_with("https://github.com/o/r")

    def test_build_passes_repo_provider_and_credentials_without_branch(self):
        pool = _pool(resolver=MagicMock(return_value={"token": "t", "url": GITHUB}))
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()) as get_toolkit:
            pool.get("https://github.com/o/r", None, branch_arg=BranchArg.NONE)
        configs = get_toolkit.call_args.kwargs["configs"]
        assert configs == {
            "token": "t",
            "url": GITHUB,
            "repo_link": "https://github.com/o/r",
            "repo_type": TYPE_GITHUB,
            "base_branch": None,
        }

    def test_second_repository_gets_its_own_wrapper(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, side_effect=[_toolkit(), _toolkit()]):
            first = pool.get("https://github.com/o/a", None, branch_arg=BranchArg.NONE)
            second = pool.get("https://github.com/o/b", None, branch_arg=BranchArg.NONE)
        assert first[0] is not second[0]

    def test_gitlab_branch_switch_uses_gitlab_attribute(self):
        toolkit = _toolkit()
        toolkit.api_wrapper = MagicMock(gitlab_branch="main")
        pool = _pool(provider=TYPE_GITLAB, url="https://gitlab.com")
        with patch(GITLAB_TOOLKIT, return_value=toolkit):
            with pool.bind("https://gitlab.com/g/r", "dev", branch_arg=BranchArg.WORK) as (wrapper, _):
                assert wrapper.gitlab_branch == "dev"

    def test_missing_credentials_reports_integration_required(self):
        pool = _pool(resolver=MagicMock(return_value={}))
        with pytest.raises(ToolException, match="GitHub integration"):
            pool.get("https://github.com/o/r", None, branch_arg=BranchArg.NONE)

    def test_unsupported_provider_rejected(self):
        with pytest.raises(ValueError, match="GitHub, GitLab or Bitbucket"):
            RepoWrapperPool("azure_devops", "https://dev.azure.com", MagicMock())

    def test_bitbucket_is_supported(self):
        assert RepoWrapperPool(TYPE_BITBUCKET, "https://bitbucket.org", MagicMock()).provider == TYPE_BITBUCKET


class TestMalformedRepoLinkNamesProviders:
    @pytest.mark.parametrize(
        "link",
        [
            "https://github.com/org",
            "https://github.com/",
            "https://github.com/o/../r",
            "https://github.com:notaport/o/r",
        ],
    )
    def test_rejection_names_supported_providers(self, link):
        with pytest.raises(ToolException, match="GitHub, GitLab or Bitbucket"):
            validate_repo_link(link, GITHUB, TYPE_GITHUB)


class TestUnreachableRepository:
    def _unreachable_toolkit(self):
        toolkit = _toolkit()
        toolkit.api_wrapper = None
        return toolkit

    def test_names_repository_and_branch_instead_of_a_credentials_error(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=self._unreachable_toolkit()):
            with (
                pytest.raises(ToolException) as error,
                pool.bind("https://github.com/o/typo", "dev", branch_arg=BranchArg.WORK),
            ):
                pass
        message = str(error.value)
        assert "https://github.com/o/typo" in message
        assert "'dev'" in message
        assert "User Settings" not in message

    def test_message_omits_branch_when_the_call_has_none(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=self._unreachable_toolkit()):
            with pytest.raises(ToolException) as error:
                pool.get("https://github.com/o/typo", None, branch_arg=BranchArg.NONE)
        assert "branch" not in str(error.value)

    def test_failed_build_is_not_cached_so_fixed_access_recovers(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, side_effect=[self._unreachable_toolkit(), _toolkit()]) as get_toolkit:
            with pytest.raises(ToolException):
                pool.get("https://github.com/o/r", None, branch_arg=BranchArg.NONE)
            wrapper, _ = pool.get("https://github.com/o/r", None, branch_arg=BranchArg.NONE)
        assert wrapper is not None
        assert get_toolkit.call_count == 2


class TestRepoLinkHardening:
    """The link is untrusted input chosen by the agent."""

    def test_scheme_downgrade_rejected(self):
        with pytest.raises(ToolException, match="https"):
            validate_repo_link("http://github.com/o/r", GITHUB, TYPE_GITHUB)

    def test_http_integration_accepts_http_links(self):
        """CR-005: http is allowed only when the link's scheme AND host exactly match the integration's."""
        link = "http://git.local/o/r"
        assert validate_repo_link(link, "http://git.local", TYPE_GITLAB) == link

    def test_www_is_kept_on_a_self_hosted_host(self):
        assert validate_repo_link("https://www.git.corp/o/r", "https://www.git.corp", TYPE_GITLAB) == (
            "https://www.git.corp/o/r"
        )
        with pytest.raises(ToolException, match="does not match the host"):
            validate_repo_link("https://git.corp/o/r", "https://www.git.corp", TYPE_GITLAB)

    @pytest.mark.parametrize(
        ("link", "integration_url", "match"),
        [
            ("http://git.local/o/r", "https://git.local", "must use https"),
            ("https://git.local/o/r", "http://git.local", "must use http"),
            ("http://other.local/o/r", "http://git.local", "does not match the host"),
            ("http://other.local/o/r", "https://git.local", "does not match the host"),
        ],
    )
    def test_scheme_or_host_mismatch_with_integration_rejected(self, link, integration_url, match):
        """Credentials never go to another scheme or host than the selected integration's."""
        with patch(GITLAB_TOOLKIT) as get_toolkit, pytest.raises(ToolException, match=match):
            validate_repo_link(link, integration_url, TYPE_GITLAB)
        get_toolkit.assert_not_called()

    @pytest.mark.parametrize("path", ["o/../../user", "o/./r", "o/%2e%2e/%2E%2E/user", "o\\..\r/x"])
    def test_dot_segments_rejected(self, path):
        with pytest.raises(ToolException, match="path"):
            validate_repo_link(f"https://github.com/{path}", GITHUB, TYPE_GITHUB)

    def test_default_port_matches(self):
        assert validate_repo_link("https://github.com:443/o/r", GITHUB, TYPE_GITHUB) == "https://github.com/o/r"

    def test_integration_url_without_host_is_rejected(self):
        with pytest.raises(ToolException, match="integration URL"):
            validate_repo_link("https://github.com/o/r", "github.com", TYPE_GITHUB)

    @pytest.mark.parametrize(
        "link, provider, url, expected",
        [
            ("https://github.com/o/r/tree/main/src", TYPE_GITHUB, GITHUB, "https://github.com/o/r"),
            ("https://github.com/o/r/pull/5", TYPE_GITHUB, GITHUB, "https://github.com/o/r"),
            (
                "https://bitbucket.org/p/r/src/main",
                TYPE_BITBUCKET,
                "https://bitbucket.org",
                "https://bitbucket.org/p/r",
            ),
            (
                "https://gitlab.com/g/sub/r/-/tree/main",
                TYPE_GITLAB,
                "https://gitlab.com",
                "https://gitlab.com/g/sub/r",
            ),
            ("https://gitlab.com/g/sub/r.git", TYPE_GITLAB, "https://gitlab.com", "https://gitlab.com/g/sub/r"),
        ],
    )
    def test_web_urls_reduce_to_the_repository(self, link, provider, url, expected):
        assert validate_repo_link(link, url, provider) == expected

    def test_resolved_credentials_for_another_host_are_refused(self):
        pool = _pool(resolver=MagicMock(return_value={"token": "t", "url": "https://gitlab.com"}))
        with patch(GITHUB_TOOLKIT) as get_toolkit, pytest.raises(ToolException, match="gitlab.com"):
            pool.get("https://github.com/o/r", None, branch_arg=BranchArg.NONE)
        get_toolkit.assert_not_called()

    def test_resolved_credentials_for_the_same_host_are_used(self):
        pool = _pool(resolver=MagicMock(return_value={"token": "t", "url": "https://api.github.com"}))
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()) as get_toolkit:
            pool.get("https://github.com/o/r", None, branch_arg=BranchArg.NONE)
        get_toolkit.assert_called_once()


class TestPerRepositoryLock:
    """Branch binding and the tool's work on one repository do not interleave."""

    def test_second_binding_waits_for_the_first_to_finish(self):
        import threading

        pool = _pool()
        entered, release, second_bound = threading.Event(), threading.Event(), threading.Event()
        seen = []

        def first():
            with pool.bind("https://github.com/o/r", "feature", branch_arg=BranchArg.WORK) as (wrapper, _):
                entered.set()
                release.wait(5)
                seen.append(wrapper.active_branch)

        def second():
            entered.wait(5)
            with pool.bind("https://github.com/o/r", "main", branch_arg=BranchArg.WORK):
                second_bound.set()

        with patch(GITHUB_TOOLKIT, return_value=_toolkit()):
            threads = [threading.Thread(target=first), threading.Thread(target=second)]
            for t in threads:
                t.start()
            entered.wait(5)
            assert not second_bound.wait(0.3)
            release.set()
            for t in threads:
                t.join(5)
        assert seen == ["feature"]
        assert second_bound.is_set()

    def test_other_repositories_are_not_blocked(self):
        import threading

        pool = _pool()
        with patch(GITHUB_TOOLKIT, side_effect=lambda **_: _toolkit()):
            with pool.bind("https://github.com/o/a", None, branch_arg=BranchArg.NONE):
                done = threading.Event()
                t = threading.Thread(
                    target=lambda: (pool.get("https://github.com/o/b", None, branch_arg=BranchArg.NONE), done.set())
                )
                t.start()
                assert done.wait(5)
                t.join(5)


class TestEmptyCredentialUrl:
    def test_credentials_without_url_are_refused(self):
        pool = _pool(resolver=MagicMock(return_value={"token": "t", "url": ""}))
        with patch(GITHUB_TOOLKIT) as get_toolkit, pytest.raises(ToolException, match="GitHub integration"):
            pool.get("https://github.com/o/r", None, branch_arg=BranchArg.NONE)
        get_toolkit.assert_not_called()


class TestRequiredBranch:
    """A work branch is named, or carried over from create_branch / set_active_branch; never defaulted."""

    @pytest.mark.parametrize("branch", [None, "", "  "])
    def test_bind_requires_branch_for_work_tools(self, branch):
        resolver = MagicMock()
        pool = _pool(resolver=resolver)
        with patch(GITHUB_TOOLKIT) as get_toolkit, pytest.raises(ToolException, match="assistant instructions"):
            pool.get(REPO, branch, branch_arg=BranchArg.WORK)
        assert BRANCH_REQUIRED_MESSAGE.startswith("branch is required")
        resolver.assert_not_called()
        get_toolkit.assert_not_called()

    def test_create_branch_and_pr_target_default_to_the_default_branch(self):
        toolkit = _toolkit()
        toolkit.api_wrapper.github_repo_instance.default_branch = "trunk"
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=toolkit):
            with pool.bind(REPO, None, branch_arg=BranchArg.BASE) as (wrapper, _):
                assert (wrapper.github_base_branch, wrapper.active_branch) == ("trunk", "trunk")
            with pool.bind(REPO, "feat", branch_arg=BranchArg.PULL_REQUEST) as (wrapper, _):
                assert (wrapper.active_branch, wrapper.github_base_branch) == ("feat", "trunk")

    def test_unknown_default_branch_is_reported(self):
        toolkit = _toolkit()
        toolkit.api_wrapper.github_repo_instance.default_branch = None
        with patch(GITHUB_TOOLKIT, return_value=toolkit), pytest.raises(ToolException, match="default branch"):
            _pool().get(REPO, None, branch_arg=BranchArg.BASE)

    def test_created_or_switched_branch_is_used_by_next_calls(self):
        toolkit = _toolkit()
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=toolkit):
            with pytest.raises(ToolException, match="branch is required"):
                pool.get(REPO, None, branch_arg=BranchArg.WORK)
            with pool.bind(REPO, None, branch_arg=BranchArg.NONE, track=True) as (wrapper, _):
                wrapper.active_branch = "feat-x"  # what set_active_branch does
            assert wrapper.active_branch == "main"
            with pool.bind(REPO, None, branch_arg=BranchArg.WORK) as (wrapper, _):
                assert wrapper.active_branch == "feat-x"
            with pool.bind(REPO, "explicit", branch_arg=BranchArg.WORK) as (wrapper, _):
                assert wrapper.active_branch == "explicit"
            with pool.bind(REPO, None, branch_arg=BranchArg.PULL_REQUEST) as (wrapper, _):
                assert wrapper.active_branch == "feat-x"
            # create_branch's branch is its start point: the remembered branch is not it
            toolkit.api_wrapper.github_repo_instance.default_branch = "main"
            with pool.bind(REPO, None, branch_arg=BranchArg.BASE) as (wrapper, _):
                assert wrapper.github_base_branch == "main"

    def test_unchanged_branch_is_not_remembered(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()):
            with pool.bind(REPO, None, branch_arg=BranchArg.NONE, track=True):
                pass  # a failed switch leaves the branch alone
            with pytest.raises(ToolException, match="branch is required"):
                pool.get(REPO, None, branch_arg=BranchArg.WORK)

    def test_invalid_link_reported_before_missing_branch(self):
        resolver = MagicMock()
        pool = _pool(resolver=resolver)
        with pytest.raises(ToolException, match="does not match"):
            pool.get("https://evil.example/o/r", None, branch_arg=BranchArg.WORK)
        resolver.assert_not_called()

    def test_named_branches_are_not_remembered(self):
        pool = _pool()
        seen = []
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()):
            with pool.bind(REPO, "feat-a", branch_arg=BranchArg.WORK) as (wrapper, _):
                seen.append(wrapper.active_branch)
            with pool.bind(REPO, "feat-b", branch_arg=BranchArg.WORK) as (wrapper, _):
                seen.append(wrapper.active_branch)
            with pytest.raises(ToolException, match="branch is required"):
                pool.get(REPO, None, branch_arg=BranchArg.WORK)
        assert seen == ["feat-a", "feat-b"]
        assert wrapper.active_branch == "main"

    def test_branchless_tool_binds_without_branch(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()):
            with pool.bind(REPO, None, branch_arg=BranchArg.NONE) as (wrapper, _):
                assert wrapper.active_branch == "main"

    def test_build_has_no_branch(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()) as get_toolkit:
            pool.get(REPO, "dev", branch_arg=BranchArg.WORK)
        assert get_toolkit.call_args.kwargs["configs"]["base_branch"] is None

    def test_create_branch_base_restored_after_call(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()):
            with pool.bind(REPO, "release", branch_arg=BranchArg.BASE) as (wrapper, _):
                assert wrapper.github_base_branch == "release"
                assert wrapper.active_branch == "release"
                wrapper.active_branch = "new-feature"  # create_branch switches to the branch it created
        assert wrapper.github_base_branch == "main"
        assert wrapper.active_branch == "main"

    def test_gitlab_create_branch_base_uses_gitlab_attribute(self):
        toolkit = _toolkit()
        toolkit.api_wrapper = MagicMock(gitlab_branch="main", gitlab_base_branch="main")
        pool = _pool(provider=TYPE_GITLAB, url="https://gitlab.com")
        with patch(GITLAB_TOOLKIT, return_value=toolkit):
            with pool.bind("https://gitlab.com/g/r", "release", branch_arg=BranchArg.BASE) as (wrapper, _):
                assert wrapper.gitlab_base_branch == "release"
        assert wrapper.gitlab_base_branch == "main"

    def test_pr_target_restored(self):
        pool = _pool()
        with patch(GITHUB_TOOLKIT, return_value=_toolkit()):
            with pool.bind(REPO, "feat", branch_arg=BranchArg.PULL_REQUEST, base_branch="develop") as (wrapper, _):
                assert (wrapper.active_branch, wrapper.github_base_branch) == ("feat", "develop")
        assert (wrapper.active_branch, wrapper.github_base_branch) == ("main", "main")

    def test_host_mismatch_still_rejected_before_toolkit_build(self):
        pool = _pool(resolver=MagicMock(return_value={"token": "t", "url": "https://other.example"}))
        with patch(GITHUB_TOOLKIT) as get_toolkit, pytest.raises(ToolException, match="belong to"):
            pool.get(REPO, "dev", branch_arg=BranchArg.WORK)
        get_toolkit.assert_not_called()


class TestToolExecuteRequiresBranch:
    """Workflow nodes call execute(**tool_args) directly, bypassing the schema."""

    def test_workflow_execute_missing_branch_raises(self):
        from codemie_tools.git.github import github_openai_tools as github

        creds = GitCredentials(repo_link=GITHUB, token="t", repo_type=TYPE_GITHUB)
        tool = github.CreateFileTool(api_wrapper=None, credentials=creds, repo_pool=_pool())
        with patch(GITHUB_TOOLKIT) as get_toolkit, pytest.raises(ToolException, match="assistant instructions"):
            tool.execute(repo_link=REPO, file_path="a", file_contents="x", commit_message="m")
        get_toolkit.assert_not_called()

    def test_gitlab_pull_request_merges_source_into_target(self):
        from codemie_tools.git.gitlab import gitlab_openai_tools as gitlab

        toolkit = _toolkit()
        seen = {}
        toolkit.api_wrapper = MagicMock(gitlab_branch="main", gitlab_base_branch="main")
        toolkit.api_wrapper.create_pull_request.side_effect = lambda *_: seen.update(
            source=toolkit.api_wrapper.gitlab_branch, target=toolkit.api_wrapper.gitlab_base_branch
        )
        creds = GitCredentials(repo_link="https://gitlab.com", token="t", repo_type=TYPE_GITLAB)
        tool = gitlab.CreatePRTool(
            api_wrapper=None, credentials=creds, repo_pool=_pool(provider=TYPE_GITLAB, url="https://gitlab.com")
        )
        with patch(GITLAB_TOOLKIT, return_value=toolkit):
            tool.execute(
                repo_link="https://gitlab.com/g/r", branch="feat", base_branch="develop", pr_title="t", pr_body="b"
            )
        assert seen == {"source": "feat", "target": "develop"}

    def test_bitbucket_pull_request_source_is_the_branch(self):
        from codemie_tools.git.bitbucket import bitbucket_openai_tools as bitbucket

        toolkit = _toolkit()
        wrapper = MagicMock(active_branch="main", base_branch="main")
        wrapper.pullrequests.create.side_effect = lambda title, source, target, body: MagicMock(
            id=f"{source}->{target}"
        )
        toolkit.api_wrapper = wrapper
        creds = GitCredentials(repo_link="https://bitbucket.org", token="t", repo_type=TYPE_BITBUCKET)
        pool = _pool(provider=TYPE_BITBUCKET, url="https://bitbucket.org")
        tool = bitbucket.CreatePRTool(repo_wrapper=None, credentials=creds, repo_pool=pool)
        with patch(
            "codemie_tools.git.bitbucket.bitbucket_toolkit.CustomBitbucketToolkit.get_toolkit", return_value=toolkit
        ):
            result = tool.execute(
                repo_link="https://bitbucket.org/p/r", branch="feat", base_branch="develop", pr_title="t", pr_body="b"
            )
        assert result == "Successfully created PR number feat->develop"

    def test_github_create_branch_starts_from_given_branch(self):
        from codemie_tools.git.github import github_openai_tools as github

        toolkit = _toolkit()
        repo = toolkit.api_wrapper.github_repo_instance
        repo.get_branch.return_value.commit.sha = "abc123"
        creds = GitCredentials(repo_link=GITHUB, token="t", repo_type=TYPE_GITHUB)
        tool = github.CreateGithubBranchTool(api_wrapper=None, credentials=creds, repo_pool=_pool())
        with patch(GITHUB_TOOLKIT, return_value=toolkit):
            result = tool.execute(repo_link=REPO, branch="release", branch_name="feat")
        repo.get_branch.assert_called_once_with("release")
        repo.create_git_ref.assert_called_once_with(ref="refs/heads/feat", sha="abc123")
        assert "feat" in result and "release" in result
        toolkit.api_wrapper.create_branch.assert_not_called()


class TestGithubPerCallBranchAndPullRequest:
    def _create_branch_tool(self, toolkit):
        from codemie_tools.git.github import github_openai_tools as github

        creds = GitCredentials(repo_link=GITHUB, token="t", repo_type=TYPE_GITHUB)
        return github.CreateGithubBranchTool(api_wrapper=None, credentials=creds, repo_pool=_pool())

    def test_create_branch_retries_a_taken_name_with_a_suffix(self):
        from github import GithubException

        toolkit = _toolkit()
        repo = toolkit.api_wrapper.github_repo_instance
        repo.get_branch.return_value.commit.sha = "abc123"
        repo.create_git_ref.side_effect = [GithubException(422, {"message": "Reference already exists"}), None]
        with patch(GITHUB_TOOLKIT, return_value=toolkit):
            result = self._create_branch_tool(toolkit).execute(repo_link=REPO, branch="release", branch_name="feat")
        assert repo.create_git_ref.call_args_list[-1].kwargs == {"ref": "refs/heads/feat_v1", "sha": "abc123"}
        assert "'feat_v1'" in result

    def test_create_branch_propagates_other_github_errors(self):
        from github import GithubException

        toolkit = _toolkit()
        repo = toolkit.api_wrapper.github_repo_instance
        repo.create_git_ref.side_effect = GithubException(403, {"message": "Forbidden"})
        with patch(GITHUB_TOOLKIT, return_value=toolkit), pytest.raises(GithubException):
            self._create_branch_tool(toolkit).execute(repo_link=REPO, branch="release", branch_name="feat")
        repo.create_git_ref.assert_called_once()

    def test_pull_request_target_is_passed_stripped(self):
        from codemie_tools.git.github import github_openai_tools as github

        toolkit = _toolkit()
        creds = GitCredentials(repo_link=GITHUB, token="t", repo_type=TYPE_GITHUB)
        tool = github.CreatePRTool(api_wrapper=None, credentials=creds, repo_pool=_pool())
        with patch(GITHUB_TOOLKIT, return_value=toolkit):
            tool.execute(repo_link=REPO, branch="feat", base_branch="  develop  ", pr_title="t", pr_body="b")
        create_pull = toolkit.api_wrapper.github_repo_instance.create_pull
        assert create_pull.call_args.kwargs["base"] == "develop"

    def test_create_branch_gives_up_after_every_candidate_name_is_taken(self):
        from github import GithubException

        from codemie_tools.git.github.github_openai_tools import _MAX_BRANCH_NAME_ATTEMPTS

        toolkit = _toolkit()
        repo = toolkit.api_wrapper.github_repo_instance
        repo.get_branch.return_value.commit.sha = "abc123"
        repo.create_git_ref.side_effect = GithubException(422, {"message": "Reference already exists"})
        with patch(GITHUB_TOOLKIT, return_value=toolkit):
            result = self._create_branch_tool(toolkit).execute(repo_link=REPO, branch="release", branch_name="feat")
        assert _MAX_BRANCH_NAME_ATTEMPTS == 1000
        assert repo.create_git_ref.call_count == _MAX_BRANCH_NAME_ATTEMPTS
        refs = [c.kwargs["ref"] for c in repo.create_git_ref.call_args_list]
        assert refs[0] == "refs/heads/feat"
        assert refs[-1] == f"refs/heads/feat_v{_MAX_BRANCH_NAME_ATTEMPTS - 1}"
        assert result == (
            "Unable to create branch. At least 1000 branches exist with names derived from "
            "proposed_branch_name: `feat`"
        )
        toolkit.api_wrapper.create_branch.assert_not_called()


def _agent_facing_messages():
    from codemie_tools.git.bitbucket.bitbucket_openai_tools import NO_BRANCH_MESSAGE

    return {
        "REPO_LINK_REQUIRED_MESSAGE": REPO_LINK_REQUIRED_MESSAGE,
        "BRANCH_REQUIRED_MESSAGE": BRANCH_REQUIRED_MESSAGE,
        "NO_BRANCH_MESSAGE": NO_BRANCH_MESSAGE,
        "AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE": AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE,
        "NO_INTEGRATION_FOUND_MESSAGE": _no_integration_found_message(),
    }


def _no_integration_found_message() -> str:
    from codemie_tools.git.utils import NO_INTEGRATION_FOUND_MESSAGE

    return NO_INTEGRATION_FOUND_MESSAGE.format(provider="GitHub")


class TestMessagesSurviveSanitizer:
    """Tool errors reach the agent through sanitize_string; it must not mask words of our own messages."""

    @pytest.mark.parametrize("name", list(_agent_facing_messages()))
    def test_message_is_unchanged_by_sanitizer(self, name):
        from codemie_tools.base.utils import sanitize_string

        message = _agent_facing_messages()[name]
        assert sanitize_string(message) == message

    def test_github_create_branch_message_survives_sanitizer_and_says_provide(self):
        """CR-003: the created branch name must reach the agent."""
        from codemie_tools.base.utils import sanitize_string
        from codemie_tools.git.github.github_openai_tools import _create_branch_from

        wrapper = MagicMock()
        wrapper.github_repo_instance.get_branch.return_value.commit.sha = "abc"
        message = _create_branch_from(wrapper, "feature-x", "main")
        assert sanitize_string(message) == message
        assert "'feature-x'" in message
        assert wrapper.active_branch == "feature-x"
        assert re.search(r"\bpass\b", message, re.IGNORECASE) is None

    def _create_file_tool(self):
        from codemie_tools.git.github import github_openai_tools as github

        creds = GitCredentials(repo_link=GITHUB, token="t", repo_type=TYPE_GITHUB)
        return github.CreateFileTool(api_wrapper=None, credentials=creds, repo_pool=_pool())

    def test_missing_repo_link_reaches_the_agent_unmasked(self):
        from codemie_tools.git.repo_scope import REPO_LINK_REQUIRED_MESSAGE

        tool_input = {"repo_link": " ", "branch": "main", "file_path": "a", "file_contents": "x", "commit_message": "m"}
        with patch(GITHUB_TOOLKIT) as get_toolkit:
            output = str(self._create_file_tool().run(tool_input))
        assert REPO_LINK_REQUIRED_MESSAGE in output
        get_toolkit.assert_not_called()

    def test_missing_branch_reaches_the_agent_unmasked(self):
        tool_input = {"repo_link": REPO, "branch": " ", "file_path": "a", "file_contents": "x", "commit_message": "m"}
        with patch(GITHUB_TOOLKIT) as get_toolkit:
            output = str(self._create_file_tool().run(tool_input))
        assert BRANCH_REQUIRED_MESSAGE in output
        get_toolkit.assert_not_called()
