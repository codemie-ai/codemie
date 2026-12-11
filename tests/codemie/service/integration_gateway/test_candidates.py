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

"""Candidates: one per upstream of an allowed integration or an `allow` row, matched by address prefix (AC4)."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from codemie.service.integration_gateway.callers import AllowedIntegration
from codemie.service.integration_gateway.candidates import (
    Candidate,
    Conflict,
    PublicHost,
    candidates_of,
    find_conflict,
    host_under,
    match,
)
from codemie.service.integration_gateway.public_hosts import host_key
from codemie.service.integration_gateway.types import Deny, DenyReason
from codemie.service.integration_gateway.urls import normalize_path, under_prefix
from codemie_integrations.values import Origin
from tests.codemie.service.integration_gateway.integrations import github, gitlab


def _integration(
    setting_id: str, host: str, base_path: str = "", *, port: int = 443, scheme: str = "https"
) -> AllowedIntegration:
    return gitlab(setting_id, f"{scheme}://{host}:{port}{base_path}")


def _address(raw: str) -> str | Deny:
    """The `/i/` remainder of a raw request path, as the route will hand it to `match`."""
    path = normalize_path(raw)
    return path if isinstance(path, Deny) else under_prefix(path, "/i/")


# --- candidates_of ---------------------------------------------------------------------------------------------------


def test_a_one_origin_integration_is_one_candidate_at_its_address_prefix():
    integration = _integration("gl", "GitLab.com", "/a")
    (candidate,) = candidates_of(integration)
    assert candidate == Candidate("gitlab.com/a/", integration, Origin("https", "gitlab.com"), "/a")


def test_an_integration_is_one_candidate_per_origin_of_its_api():
    integration = github("gh", "https://github.com")
    web, api, uploads = candidates_of(integration)
    assert (web.prefix, web.origin, web.base_path) == ("github.com/", Origin("https", "github.com"), "")
    assert (api.prefix, api.origin, api.base_path) == ("api.github.com/", Origin("https", "api.github.com"), "")
    assert (uploads.prefix, uploads.origin) == ("uploads.github.com/", Origin("https", "uploads.github.com"))
    assert web.owner is integration and api.owner is integration and uploads.owner is integration


def test_a_server_api_origin_candidate_is_under_its_own_host():
    _, api, api_root = candidates_of(github("ghe", "https://ghe.corp"))
    assert api.prefix == "ghe.corp/api/v3/"
    assert api_root.prefix == "ghe.corp/api/"  # GraphQL and release asset uploads (CR-011)


def test_an_api_host_url_gives_two_candidates_at_one_prefix_so_its_address_stays_denied():
    """Today's deny is kept: a GitHub URL that is the API host itself claims its address twice."""
    candidates = candidates_of(github("gh", "https://api.github.com"))
    assert [c.prefix for c in candidates] == ["api.github.com/", "api.github.com/", "uploads.github.com/"]
    result = match(candidates, "api.github.com/repos/o/r")
    assert isinstance(result, Deny) and result.reason is DenyReason.NO_INTEGRATION


# --- match -----------------------------------------------------------------------------------------------------------


def test_a_sibling_segment_never_matches_a_shorter_prefix():
    (candidate,) = candidates_of(_integration("gl", "gitlab.com", "/a"))
    result = match([candidate], "gitlab.com/ab/x")
    assert isinstance(result, Deny) and result.reason is DenyReason.NO_INTEGRATION


def test_the_address_prefix_itself_matches_with_an_empty_rest():
    (candidate,) = candidates_of(_integration("gl", "gitlab.com", "/a"))
    assert match([candidate], "gitlab.com/a") == (candidate, "")


def test_the_host_is_compared_case_insensitively_and_the_path_is_not():
    (candidate,) = candidates_of(_integration("gl", "gitlab.com", "/a"))
    assert match([candidate], "GitLab.COM/a/Repo") == (candidate, "Repo")
    assert isinstance(match([candidate], "gitlab.com/A/Repo"), Deny)


def test_a_custom_port_is_part_of_the_address():
    (candidate,) = candidates_of(_integration("c", "git.corp", port=8443))
    assert candidate.prefix == "git.corp:8443/"
    assert match([candidate], "git.corp:8443/g/r.git/info/refs") == (candidate, "g/r.git/info/refs")
    assert isinstance(match([candidate], "git.corp/g/r.git/info/refs"), Deny)
    assert isinstance(match([candidate], "git.corp:9443/g/r.git/info/refs"), Deny)


def test_the_scheme_default_port_in_the_address_is_dropped():
    (candidate,) = candidates_of(_integration("c", "git.corp"))
    assert match([candidate], "git.corp:443/g/r") == (candidate, "g/r")
    assert isinstance(match([candidate], "git.corp:80/g/r"), Deny)


def test_no_candidate_under_the_address_is_no_integration():
    result = match(candidates_of(_integration("gl", "gitlab.com")), "github.com/o/r")
    assert isinstance(result, Deny) and result.reason is DenyReason.NO_INTEGRATION
    assert isinstance(match([], "gitlab.com/x"), Deny)


def test_equal_prefixes_at_request_time_are_no_integration_and_log_both_owners():
    first = candidates_of(_integration("setting-one", "gitlab.com"))
    second = candidates_of(_integration("setting-two", "GITLAB.com"))
    with patch("codemie.service.integration_gateway.candidates.logger") as logger:
        result = match([*first, *second], "gitlab.com/g/r")
    assert isinstance(result, Deny) and result.reason is DenyReason.NO_INTEGRATION
    logger.warning.assert_called_once()
    logged = " ".join(str(arg) for arg in logger.warning.call_args.args)
    assert "setting-one" in logged and "setting-two" in logged


def test_the_longest_prefix_wins():
    short = candidates_of(_integration("root", "gitlab.com"))
    long = candidates_of(_integration("group", "gitlab.com", "/a"))
    assert match([*short, *long], "gitlab.com/a/r") == (long[0], "r")
    assert match([*short, *long], "gitlab.com/b/r") == (short[0], "b/r")


def test_the_api_origin_candidate_wins_on_its_own_host():
    git, api, _ = candidates_of(github("gh", "https://github.com"))
    assert match([git, api], _address("/i/api.github.com/repos/o/r/info/refs")) == (api, "repos/o/r/info/refs")
    assert match([git, api], _address("/i/github.com/o/r.git/info/refs")) == (git, "o/r.git/info/refs")


def test_a_server_repository_literally_under_the_api_base_goes_to_the_api_candidate():
    """Pinned: the longer API prefix owns `<host>/api/v3/…`; such a repository is not reachable through git."""
    git, api, api_root = candidates_of(github("ghe", "https://ghe.corp"))
    assert match([git, api, api_root], "ghe.corp/api/v3/o/r.git/info/refs") == (api, "o/r.git/info/refs")
    assert match([git, api], "ghe.corp/api/o/r.git/info/refs") == (git, "api/o/r.git/info/refs")
    assert match([git, api, api_root], "ghe.corp/api/graphql") == (api_root, "graphql")


def test_a_public_host_candidate_is_matched_like_any_other():
    row = PublicHost("registry.npmjs.org", Origin("https", "registry.npmjs.org"))
    candidate = Candidate("registry.npmjs.org/", row, row.origin, row.base_path)
    assert match([candidate], "registry.npmjs.org/left-pad") == (candidate, "left-pad")


@pytest.mark.parametrize("raw", ["/i/[::1]/x", "/i/[fe80::1]:8443/g/r"])
def test_a_bracketed_ipv6_address_is_refused_as_bad_path(raw):
    """Decision: IPv6 literal addresses are not accepted in part 1."""
    result = normalize_path(raw)
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH


# --- host_under ------------------------------------------------------------------------------------------------------

_NPM = frozenset({host_key("registry.npmjs.org")})


@pytest.mark.parametrize(
    "address",
    [
        "registry.npmjs.org/left-pad",
        "registry.npmjs.org/",
        "registry.npmjs.org",
        "Registry.NPMJS.org/left-pad",
        "registry.npmjs.org:443/left-pad",
        "REGISTRY.NPMJS.ORG:443/left-pad",
    ],
)
def test_a_public_host_owns_every_address_on_its_host(address):
    assert host_under(address, _NPM) == "registry.npmjs.org"


@pytest.mark.parametrize(
    "address",
    ["registry.npmjs.org:80/x", "registry.npmjs.org:8443/x", "npmjs.org/x", "x.registry.npmjs.org/x"],
)
def test_another_host_or_port_is_not_a_public_host(address):
    assert host_under(address, _NPM) is None


def test_a_public_host_on_a_port_owns_only_that_port():
    hosts = frozenset({host_key("Registry.Corp:8443")})
    assert host_under("registry.corp:8443/other", hosts) == "registry.corp:8443"
    assert host_under("registry.corp/other", hosts) is None


@pytest.mark.parametrize(
    ("configured", "key"), [("registry.npmjs.org:443", "registry.npmjs.org"), ("A.B:80", "a.b:80")]
)
def test_host_key_drops_the_https_default_port_and_lower_cases(configured, key):
    assert host_key(configured) == key


def test_without_public_hosts_nothing_is_owned():
    assert host_under("registry.npmjs.org/x", frozenset()) is None


# --- find_conflict ---------------------------------------------------------------------------------------------------


def test_no_conflict_between_distinct_prefixes():
    candidates = [
        *candidates_of(_integration("a", "gitlab.com", "/a")),
        *candidates_of(_integration("b", "gitlab.com")),
    ]
    assert find_conflict(candidates) is None


def test_two_equal_prefixes_conflict_naming_both_owners_and_the_address():
    candidates = [
        *candidates_of(_integration("a", "gitlab.com")),
        *candidates_of(_integration("b", "GitLab.com", port=443)),
    ]
    assert find_conflict(candidates) == Conflict("a", "b", "gitlab.com/")
