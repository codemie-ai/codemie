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

"""Per-call repository scope for the curated Git tools.

Without a Code data source, the pinned Git integration supplies credentials and provider,
and the repository is named on every tool call. The API wrappers take their host from the
repository link, so a link is only accepted when its host is the integration's host — an
agent-chosen (possibly prompt-injected) link must never receive the integration's token.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from enum import Enum
from typing import Any
from urllib.parse import ParseResult, unquote, urlparse

from langchain_core.tools import ToolException

from codemie_tools.base.base_toolkit import BaseToolkit

from codemie_tools.git.utils import (
    NO_INTEGRATION_FOUND_MESSAGE,
    TYPE_BITBUCKET,
    TYPE_GITHUB,
    TYPE_GITLAB,
    GitCredentials,
)

SUPPORTED_PER_CALL_PROVIDERS = (TYPE_GITHUB, TYPE_GITLAB, TYPE_BITBUCKET)
SUPPORTED_PROVIDERS_TEXT = "GitHub, GitLab or Bitbucket"
PROVIDER_NAMES = {TYPE_GITHUB: "GitHub", TYPE_GITLAB: "GitLab", TYPE_BITBUCKET: "Bitbucket"}

REPO_LINK_REQUIRED_MESSAGE = (
    "repo_link is required: provide the URL of the repository to work on (e.g. https://github.com/org/repo)."
    " Take it from the assistant instructions and provide it on every call; never guess one."
)


class BranchArg(str, Enum):
    """Which per-call branch arguments a Git tool takes, and what they mean."""

    NONE = "none"  # list_branches_in_repo, get_pr_changes, create_pr_change_comment, set_active_branch
    WORK = "work"  # create_file, update_file, update_file_diff, delete_file: `branch` is the branch to work on
    BASE = "base"  # create_branch: `branch` is the existing branch to create the new branch from
    PULL_REQUEST = "pr"  # create_pull_request: `branch` is the source, `base_branch` the target


BRANCH_REQUIRED_MESSAGE = (
    "branch is required: provide the branch this call works on (take it from the assistant instructions), or"
    " create or switch to a branch in this repository first; it is then used when no branch is given."
    " Changes are never written to the default branch implicitly."
)
NO_DEFAULT_BRANCH_MESSAGE = "Cannot determine the default branch of '{link}'; provide the branch explicitly."
# Tools whose result is the branch later calls on the same repository work on.
BRANCH_TRACKING_TOOLS = ("create_branch", "set_active_branch")
AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE = "Azure DevOps Repos still needs a Code data source."

_AZURE_DEVOPS_HOSTS = ("dev.azure.com", "visualstudio.com")
# API hosts some integrations store instead of the web host that repository URLs use.
_HOST_ALIASES = {"api.github.com": "github.com", "api.bitbucket.org": "bitbucket.org"}
# Only these hosts serve the same site with and without "www."; any other host is kept exactly.
_PUBLIC_HOSTS = frozenset({"github.com", "gitlab.com", "bitbucket.org"})

# Attribute each provider's wrapper reads its working branch from.
_ACTIVE_BRANCH_ATTR = {TYPE_GITHUB: "active_branch", TYPE_GITLAB: "gitlab_branch", TYPE_BITBUCKET: "active_branch"}
# Attribute each provider's wrapper creates branches from and merges pull requests into.
_BASE_BRANCH_ATTR = {
    TYPE_GITHUB: "github_base_branch",
    TYPE_GITLAB: "gitlab_base_branch",
    TYPE_BITBUCKET: "base_branch",
}


_DEFAULT_PORTS = {"http": 80, "https": 443}
_REPOSITORY_URL_HINT = f"Only {SUPPORTED_PROVIDERS_TEXT} repository URLs are supported."
_NOT_A_REPOSITORY_URL_MESSAGE = (
    f"The repository link is not a repository URL. Use an https URL of a {SUPPORTED_PROVIDERS_TEXT} repository."
)


def _shown(parsed: ParseResult) -> str:
    """The link without credentials, query or fragment: the only form an error message may quote."""
    return f"{parsed.scheme}://{_host(parsed)}{parsed.path}"


def shown_repo_link(repo_link: Any) -> str:
    """A repository link as it may appear in logs: scheme, host and path, or a placeholder when it cannot be parsed."""
    try:
        parsed = urlparse(str(repo_link).strip())
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return _shown(parsed)
    except ValueError:
        pass
    return "<unparseable repository link>"


def _host(parsed: ParseResult) -> str:
    host = (parsed.hostname or "").lower()
    if host.removeprefix("www.") in _PUBLIC_HOSTS:
        host = host.removeprefix("www.")
    host = _HOST_ALIASES.get(host, host)
    port = parsed.port if parsed.port != _DEFAULT_PORTS.get(parsed.scheme) else None
    return f"{host}:{port}" if port else host


def url_host(url: str) -> str:
    """Normalized host of a URL: lowercased, no www. on public hosts, API hosts mapped to their web host, no default port."""
    return _host(urlparse((url or "").strip()))


def _repository_path(path: str, provider: str) -> str:
    """owner/repo (GitLab: group/.../repo) from a repository or web URL path such as /o/r/tree/main."""
    segments = [segment for segment in path.split("/") if segment]
    if provider == TYPE_GITLAB:
        if "-" in segments:
            segments = segments[: segments.index("-")]
    else:
        segments = segments[:2]
    if segments:
        segments[-1] = segments[-1].removesuffix(".git")
    return "/".join(segments)


def _parse_repo_link(repo_link: str | None) -> tuple[str, ParseResult]:
    """Checks that need only the link itself; run before any credential lookup."""
    link = (repo_link or "").strip()
    if not link:
        raise ToolException(REPO_LINK_REQUIRED_MESSAGE)
    try:
        parsed = urlparse(link)
    except ValueError:
        # urlparse quotes the whole host part, credentials included, in its error.
        raise ToolException(_NOT_A_REPOSITORY_URL_MESSAGE) from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ToolException(_NOT_A_REPOSITORY_URL_MESSAGE)
    if any(parsed.hostname.lower().endswith(h) for h in _AZURE_DEVOPS_HOSTS):
        raise ToolException(AZURE_DEVOPS_NOT_SUPPORTED_MESSAGE)
    if parsed.username or parsed.password:
        raise ToolException("The repository URL must not contain credentials.")
    try:
        _ = parsed.port  # raises ValueError for a non-numeric or out-of-range port
    except ValueError as exc:
        raise ToolException(f"The repository URL has an invalid port. {_REPOSITORY_URL_HINT}") from exc
    return link, parsed


def validate_repo_link(repo_link: str | None, integration_url: str, provider: str) -> str:
    """Return the normalized repository link, or raise ToolException before any network call.

    The link is untrusted (agent-chosen), and the API wrappers take their host from it: it must use
    the pinned integration's scheme and host, and its path may only name a repository.
    """
    link, parsed = _parse_repo_link(repo_link)
    integration = urlparse(integration_url.strip())
    if integration.scheme not in ("http", "https") or not integration.hostname:
        raise ToolException(
            f"The Git integration URL '{integration_url}' selected on the Git toolkit is not a valid server URL"
            " (e.g. https://github.com). Fix it in 'Integrations'."
        )

    repo_host = _host(parsed)
    integration_host = _host(integration)
    if repo_host != integration_host:
        raise ToolException(
            f"Repository host '{repo_host}' does not match the host of the Git integration selected on "
            f"the Git toolkit ('{integration_host}'). Only {PROVIDER_NAMES.get(provider, provider)} "
            f"repositories on '{integration_host}' can be used with this integration."
        )

    if parsed.scheme != integration.scheme:
        raise ToolException(
            f"The repository URL must use {integration.scheme}, like the Git integration selected on the Git toolkit."
        )

    decoded = unquote(parsed.path)
    if "\\" in decoded or any(segment in (".", "..") for segment in decoded.split("/")):
        raise ToolException(
            f"'{_shown(parsed)}' has an invalid path; name the repository as https://{repo_host}/org/repo. "
            f"{_REPOSITORY_URL_HINT}"
        )
    path = _repository_path(parsed.path, provider)
    if path.count("/") < 1:
        raise ToolException(
            f"'{_shown(parsed)}' must include the repository owner and repository name, e.g. https://{repo_host}/org/repo. "
            f"{_REPOSITORY_URL_HINT}"
        )
    return f"{parsed.scheme}://{repo_host}/{path}"


def _default_branch(provider: str, wrapper: Any, link: str) -> str:
    """The repository's own default branch, as the provider reports it."""
    if provider == TYPE_GITHUB:
        name = wrapper.github_repo_instance.default_branch
    elif provider == TYPE_GITLAB:
        name = wrapper.gitlab_repo_instance.default_branch
    else:
        name = ((getattr(wrapper, "data", None) or {}).get("mainbranch") or {}).get("name")
    if not name:
        raise ToolException(NO_DEFAULT_BRANCH_MESSAGE.format(link=link))
    return name


def _unreachable_repository_message(link: str, branches: dict[str, str]) -> str:
    branch_names = sorted(set(branches.values()))
    on_branch = f" (branch {', '.join(repr(name) for name in branch_names)})" if branch_names else ""
    return (
        f"Cannot access repository '{link}'{on_branch} with the Git integration selected on the Git toolkit: "
        "it does not exist, the integration's token has no access to it, or the server is unreachable. "
        "Check the repository URL and the integration's access."
    )


def _provider_toolkit(provider: str) -> type[BaseToolkit]:
    # Imported lazily: the provider toolkits import the tools, which import this module.
    if provider == TYPE_GITHUB:
        from codemie_tools.git.github.github_toolkit import CustomGitHubToolkit

        return CustomGitHubToolkit
    if provider == TYPE_GITLAB:
        from codemie_tools.git.gitlab.gitlab_toolkit import CustomGitLabToolkit

        return CustomGitLabToolkit
    from codemie_tools.git.bitbucket.bitbucket_toolkit import CustomBitbucketToolkit

    return CustomBitbucketToolkit


class RepoWrapperPool:
    """Provider API wrappers for per-call repositories, shared by every tool of one toolkit build.

    Keyed by repository only. A call's branches are set on the wrapper for that call alone and restored
    when it returns. A branch omitted by the call is the one last created or switched to in that
    repository; create_branch and the pull request target fall back to the repository's default branch.
    """

    def __init__(
        self,
        provider: str,
        integration_url: str,
        creds_resolver: Callable[[str], dict[str, Any]],
    ) -> None:
        if provider not in SUPPORTED_PER_CALL_PROVIDERS:
            raise ValueError(
                f"Git tools without a Code data source support {SUPPORTED_PROVIDERS_TEXT} integrations, "
                f"not '{provider}'."
            )
        self.provider = provider
        self.integration_url = integration_url
        self._creds_resolver = creds_resolver
        self._entries: dict[str, tuple[Any, GitCredentials]] = {}
        self._last_branch: dict[str, str] = {}  # per repository: branch last created or switched to
        self._repo_locks: dict[str, threading.RLock] = {}
        self._lock = threading.Lock()  # guards _repo_locks only; never held across network calls

    @contextmanager
    def bind(
        self,
        repo_link: str | None,
        branch: str | None,
        *,
        branch_arg: BranchArg,
        base_branch: str | None = None,
        track: bool = False,
    ) -> Iterator[tuple[Any, GitCredentials]]:
        """Wrapper and credentials for the repository, held exclusively until the block exits.

        The link is checked first, then the branches branch_arg requires, both before any credential
        lookup or network call. The branches are set on the wrapper for this block only. Holding the
        repository's lock through the tool's work keeps a concurrent call from switching them midway.
        With track, the branch the tool leaves active on the wrapper is remembered for the repository.
        """
        link = validate_repo_link(repo_link, self.integration_url, self.provider)
        with self._lock:
            repo_lock = self._repo_locks.setdefault(link, threading.RLock())
        with repo_lock:
            named = (branch or "").strip()
            # create_branch's branch is the start point: default branch, never the remembered one
            work = named or (None if branch_arg == BranchArg.BASE else self._last_branch.get(link))
            if branch_arg in (BranchArg.WORK, BranchArg.PULL_REQUEST) and not work:
                raise ToolException(BRANCH_REQUIRED_MESSAGE)
            wrapper, creds = self._entries.get(link) or self._build(link)
            if wrapper is None:
                raise ToolException(_unreachable_repository_message(link, {"branch": work} if work else {}))
            branches = self._branch_attrs(branch_arg, work, base_branch, wrapper, link)
            active = _ACTIVE_BRANCH_ATTR[self.provider]
            marker = branches.get(active)
            if track:
                branches.setdefault(active, None)  # what the tool leaves here is the branch it created or switched to
            previous = {attr: getattr(wrapper, attr, None) for attr in branches}
            for attr, value in branches.items():
                setattr(wrapper, attr, value)
            try:
                yield wrapper, creds
                current = getattr(wrapper, active, None)
                if track and current and current != marker:
                    self._last_branch[link] = current
            finally:
                for attr, value in previous.items():
                    setattr(wrapper, attr, value)

    def get(
        self,
        repo_link: str | None,
        branch: str | None,
        *,
        branch_arg: BranchArg,
        base_branch: str | None = None,
        track: bool = False,
    ) -> tuple[Any, GitCredentials]:
        """Like bind, without holding the repository afterwards."""
        with self.bind(repo_link, branch, branch_arg=branch_arg, base_branch=base_branch, track=track) as entry:
            return entry

    @property
    def active_branch_attr(self) -> str:
        return _ACTIVE_BRANCH_ATTR[self.provider]

    @property
    def base_branch_attr(self) -> str:
        return _BASE_BRANCH_ATTR[self.provider]

    def _branch_attrs(
        self, branch_arg: BranchArg, work: str | None, base_branch: str | None, wrapper: Any, link: str
    ) -> dict[str, str | None]:
        """Wrapper attributes to set for this call, per the role of its branch arguments."""
        active, base = self.active_branch_attr, self.base_branch_attr
        if branch_arg == BranchArg.WORK:
            return {active: work}
        if branch_arg == BranchArg.BASE:
            start = work or _default_branch(self.provider, wrapper, link)
            # GitHub reads the branch to create from via active_branch too (see CreateGithubBranchTool).
            return {base: start, active: start} if self.provider == TYPE_GITHUB else {base: start}
        if branch_arg == BranchArg.PULL_REQUEST:
            target = (base_branch or "").strip() or _default_branch(self.provider, wrapper, link)
            return {active: work, base: target}
        return {}

    def _build(self, link: str) -> tuple[Any, GitCredentials]:
        integration_configs = self._creds_resolver(link)
        creds_url = (integration_configs.get("url") or "").strip()
        if not creds_url:
            # No integration matched: never build a client from credentials of unknown origin.
            raise ToolException(NO_INTEGRATION_FOUND_MESSAGE.format(provider=PROVIDER_NAMES[self.provider]))
        if _host(urlparse(creds_url)) != _host(urlparse(link)):
            # The resolved credentials belong to another server; never send them to this one.
            raise ToolException(
                f"The Git credentials resolved for '{link}' belong to '{_host(urlparse(creds_url))}'. "
                "Select a Git integration for this repository's host on the Git toolkit."
            )
        configs = {**integration_configs, "repo_link": link, "repo_type": self.provider, "base_branch": None}
        provider_name = PROVIDER_NAMES[self.provider]
        try:
            toolkit = _provider_toolkit(self.provider).get_toolkit(configs=configs)
        except ValueError as exc:
            # GitCredentials rejects configs without a token (or GitHub App keys).
            raise ToolException(NO_INTEGRATION_FOUND_MESSAGE.format(provider=provider_name)) from exc

        wrapper = getattr(toolkit, "api_wrapper", None)
        creds = toolkit.git_creds
        if wrapper is not None:
            self._entries[link] = (wrapper, creds)
        return wrapper, creds
