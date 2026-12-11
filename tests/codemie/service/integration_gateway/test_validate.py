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

from __future__ import annotations

import json

import pytest

from codemie.service.integration_gateway import validate as validate_module
from codemie.service.integration_gateway.approvals import ApprovalRef, PartialBodyBinding, api_write_binding, gate
from codemie.service.integration_gateway.callers import AllowedIntegration
from codemie.service.integration_gateway.candidates import candidates_of, match
from codemie.service.integration_gateway.catalogue import Catalogue, PathEntry, Route, Rule, load_catalogue
from codemie.service.integration_gateway.contract.loader import contract_path
from codemie.service.integration_gateway.types import Deny, DenyReason, E5Request
from codemie_integrations.values import Origin
from tests.codemie.service.integration_gateway.integrations import address, github, gitlab, jira
from codemie.service.integration_gateway.validate import (
    MAX_BODY_PREFIX,
    SelectedRequest,
    ValidatedRequest,
    select_path,
    validate,
)

CATALOGUE = load_catalogue()
TOKEN = "caller-secret-token"
GITLAB = gitlab("gl-1", "https://git.example:8443/gl")
GL_AT = "git.example:8443/gl"


def _request(**overrides) -> E5Request:
    fields = {
        "header_names": (),
        "body_prefix": b"",
        "body_complete": True,
        "caller_token": TOKEN,
        "route_id": "i",
        "method": "GET",
        "raw_path": f"/i/{GL_AT}/g/r.git/info/refs",
        "raw_query": "service=git-upload-pack",
    }
    fields.update(overrides)
    return E5Request(**fields)


def _i(rest: str, *, at: str = GL_AT, **overrides) -> E5Request:
    fields = {"route_id": "i", "raw_path": f"/i/{at}/{rest}", "raw_query": None}
    fields.update(overrides)
    return _request(**fields)


def _pick(
    request: E5Request, validated: ValidatedRequest, integration: AllowedIntegration, catalogue: Catalogue = CATALOGUE
) -> SelectedRequest | Deny:
    """Match the request address over the integration's candidates, then select the path under the match."""
    matched = match(candidates_of(integration), validated.remainder)
    if isinstance(matched, Deny):
        return matched
    candidate, rest = matched
    return select_path(request, validated, candidate, rest, catalogue)


def _denied(request: E5Request, reason: DenyReason) -> Deny:
    result = validate(request, CATALOGUE)
    assert isinstance(result, Deny)
    assert result.reason is reason
    assert TOKEN not in result.message
    return result


def _select_denied(request: E5Request, reason: DenyReason) -> Deny:
    validated = validate(request, CATALOGUE)
    assert isinstance(validated, ValidatedRequest)
    result = _pick(request, validated, GITLAB)
    assert isinstance(result, Deny)
    assert result.reason is reason
    assert TOKEN not in result.message
    return result


@pytest.mark.parametrize("token", [None, ""])
def test_missing_caller_token_is_invalid_caller(token):
    _denied(_request(caller_token=token), DenyReason.INVALID_CALLER)


def test_token_check_runs_before_route_check():
    _denied(_request(caller_token=None, route_id=None), DenyReason.INVALID_CALLER)


@pytest.mark.parametrize("route_id", [None, "", "nope", "llm", "gitlab-git", "gitlab-api"])
def test_missing_unknown_llm_or_removed_host_route_is_unknown_route(route_id):
    _denied(_request(route_id=route_id), DenyReason.UNKNOWN_ROUTE)


def test_path_outside_route_prefix_is_unknown_route():
    _denied(_request(raw_path="/gitlab-api/x"), DenyReason.UNKNOWN_ROUTE)


@pytest.mark.parametrize(
    "overrides",
    [
        {"method": None},
        {"method": ""},
        {"raw_path": None},
        {"raw_path": ""},
        {"raw_path": f"/i/{GL_AT}/g/r.git/git-receive-pack, /i/{GL_AT}/g/r.git/git-upload-pack"},
        {"raw_path": f"/i/{GL_AT}/g/r.git/git-receive-pack,/i/{GL_AT}/g/r.git/git-upload-pack"},
        {"raw_path": "/i/../x"},
    ],
)
def test_missing_method_or_path_or_bad_path_is_bad_path(overrides):
    _denied(_request(**overrides), DenyReason.BAD_PATH)


def test_oversized_body_prefix_is_internal_and_skips_scanner(monkeypatch):
    calls = []
    monkeypatch.setattr(validate_module, "find_method_override", lambda *a: calls.append(a) or False)
    _denied(_request(body_prefix=b"x" * (MAX_BODY_PREFIX + 1)), DenyReason.INTERNAL)
    assert calls == []


def test_body_prefix_at_limit_is_scanned_once_after_selection(monkeypatch):
    calls = []
    monkeypatch.setattr(validate_module, "find_method_override", lambda *a: calls.append(a) or False)
    request = _request(body_prefix=b"x" * MAX_BODY_PREFIX)
    validated = validate(request, CATALOGUE)
    assert isinstance(validated, ValidatedRequest)
    assert calls == []
    assert isinstance(_pick(request, validated, GITLAB), SelectedRequest)
    assert len(calls) == 1


def test_method_override_in_query_is_bad_path():
    result = _select_denied(_request(raw_query="_method=abc123secret"), DenyReason.BAD_PATH)
    assert "abc123secret" not in result.message


def test_gitlab_credential_in_query_is_not_special():
    """One rule (§5.8): no per-type caller-credential name is refused; the allow overwrites `Authorization`."""
    request = _request(raw_query="service=git-upload-pack&private_token=abc123secret")
    validated = validate(request, CATALOGUE)
    assert isinstance(validated, ValidatedRequest)
    assert isinstance(_pick(request, validated, GITLAB), SelectedRequest)


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "POST", "DELETE"])
def test_validate_read_methods_are_the_tool_safe_answers(method):
    from codemie_tools.base.codemie_tool import CodeMieTool

    assert (method in validate_module._READ_METHODS) is CodeMieTool._http_method_is_safe({"method": method})


def test_validate_and_protocol_share_one_read_method_set():
    from codemie.core.tool_confirmation_policy import SAFE_HTTP_METHODS
    from codemie.service.integration_gateway.protocol import READ_METHODS

    assert validate_module._READ_METHODS is SAFE_HTTP_METHODS
    assert READ_METHODS is SAFE_HTTP_METHODS


def test_valid_git_request():
    request = _request()
    result = validate(request, CATALOGUE)
    assert isinstance(result, ValidatedRequest)
    assert result.route is CATALOGUE.route("i")
    assert result.remainder == f"{GL_AT}/g/r.git/info/refs"
    selected = _pick(request, result, GITLAB)
    assert isinstance(selected, SelectedRequest)
    assert selected.normalized_url == "https://git.example:8443/gl/g/r.git/info/refs?service=git-upload-pack"


@pytest.mark.parametrize("raw_path", ["//i/git.example//x", "/%69/git.example/x"])
def test_path_forms_normalize_under_prefix(raw_path):
    result = validate(_request(raw_path=raw_path, raw_query=None), CATALOGUE)
    assert isinstance(result, ValidatedRequest)
    assert result.remainder == "git.example/x"


@pytest.mark.parametrize("raw_query", ["a=1#frag", "a=1\x00", "a=b c", "a=%zz", "a=\u00e9"])
def test_malformed_query_is_bad_path(raw_query):
    _denied(_request(raw_query=raw_query), DenyReason.BAD_PATH)


def _single_route_catalogue(route_class: str, listener: str) -> Catalogue:
    upstream_base = None if route_class == "integration" else "http://h/"
    return Catalogue(
        [Route(route_id="r", listener=listener, prefix="/r/", route_class=route_class, upstream_base=upstream_base)]
    )


@pytest.mark.parametrize(("route_class", "listener"), [("llm", "a-int"), ("llm", "a-llm"), ("integration", "a-llm")])
def test_a_route_other_than_an_integration_route_off_the_llm_listener_is_unknown(route_class, listener):
    catalogue = _single_route_catalogue(route_class, listener)
    result = validate(_request(route_id="r", raw_path="/r/x", raw_query=None), catalogue)
    assert isinstance(result, Deny) and result.reason is DenyReason.UNKNOWN_ROUTE


def test_integration_route_on_the_integration_listener_is_validated():
    catalogue = _single_route_catalogue("integration", "a-int")
    assert isinstance(validate(_request(route_id="r", raw_path="/r/x", raw_query=None), catalogue), ValidatedRequest)


class _PendingSink:
    async def find_or_create(self, binding, display=None) -> ApprovalRef:
        return ApprovalRef("ap-1", "pending")

    async def claim(self, approval_id, request_id):
        return None


@pytest.mark.asyncio
async def test_truncated_9_kib_json_commit_clears_validation_and_reaches_the_approval_gate():
    """AC12: names in string values are not keys; the partial write needs an approval even under auto_approve."""
    cases = json.loads(contract_path("vectors/caller_credentials.json").read_text())["cases"]
    case = next(c for c in cases if c["name"] == "9 KiB truncated json commit mentioning names in values")
    request = _i(
        "api/v4/projects/1/repository/commits",
        method="POST",
        content_type=case["content_type"],
        body_prefix=case["body"].encode(),
        body_complete=case["body_complete"],
    )
    selected = _selected(request)
    assert isinstance(selected, SelectedRequest)
    binding = api_write_binding("s1", "POST", selected.normalized_url, request.body_prefix, request.body_complete)
    assert isinstance(binding, PartialBodyBinding)
    result = await gate(binding, False, False, _PendingSink())  # auto_approve does not ask; the write is unsafe
    assert isinstance(result, Deny) and result.reason is DenyReason.APPROVAL_REQUIRED
    assert "not fully inspected" in result.message


# --- CR-004: reads whose body was not fully inspected ---------------------------------------------------------------

# 8 KiB of padding: a `&private_token=` placed after it is never seen by the body scan.
PADDING = b"a=" + b"x" * (MAX_BODY_PREFIX - 2)


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS"])
@pytest.mark.parametrize("rest", ["g/r.git/info/refs", "api/v4/projects"])
@pytest.mark.parametrize("content_type", [None, "application/x-www-form-urlencoded", "application/octet-stream"])
def test_read_method_with_partial_body_is_bad_path(method, rest, content_type):
    request = _i(rest, method=method, content_type=content_type, body_prefix=PADDING, body_complete=False)
    _select_denied(request, DenyReason.BAD_PATH)


def test_read_method_with_complete_body_still_validates():
    assert isinstance(_selected(_request(body_prefix=PADDING, body_complete=True)), SelectedRequest)


def test_large_upload_pack_with_partial_body_is_allowed_as_a_read():
    from codemie.service.integration_gateway.classify import RawFacts, classify

    request = _i(
        "g/r.git/git-upload-pack",
        method="POST",
        content_type="application/x-git-upload-pack-request",
        body_prefix=b"0032want " + b"0" * (MAX_BODY_PREFIX - 9),
        body_complete=False,
    )
    selected = _selected(request)
    assert isinstance(selected, SelectedRequest)
    assert selected.path_class == "git"
    assert classify("POST", selected.rest, selected.path_class, raw=RawFacts(body_complete=False)) == "read"


@pytest.mark.asyncio
async def test_override_read_with_partial_body_needs_approval_even_under_auto():
    from codemie.service.integration_gateway.catalogue import Override
    from codemie.service.integration_gateway.classify import RawFacts, classify

    rule = Rule(
        "gitlab",
        "Git",
        (PathEntry("api/v4/**", "api"),),
        (Override("POST", "api/v4/graphql", "read"),),
    )
    catalogue = Catalogue(CATALOGUE.routes, [rule])
    request = _i(
        "api/v4/graphql",
        method="POST",
        content_type="application/json",
        body_prefix=b'{"query": "' + b"x" * 8000,
        body_complete=False,
    )
    selected = _selected(request, catalogue)
    assert isinstance(selected, SelectedRequest)
    overrides = rule.classification_overrides
    assert classify("POST", selected.rest, selected.path_class, overrides, RawFacts(body_complete=False)) == "write"
    binding = api_write_binding("s1", "POST", selected.normalized_url, request.body_prefix, request.body_complete)
    assert isinstance(binding, PartialBodyBinding)
    result = await gate(binding, False, False, _PendingSink())  # auto_approve does not ask; the write is unsafe
    assert isinstance(result, Deny) and result.reason is DenyReason.APPROVAL_REQUIRED


def test_locate_returns_route_and_url_for_a_request_check_query_refuses():
    from codemie.service.integration_gateway.validate import locate

    request = _request(raw_query="a=%zz")
    assert isinstance(validate(request, CATALOGUE), Deny)
    route, url = locate(request, CATALOGUE)
    assert route is CATALOGUE.route("i")
    assert url == f"/i/{GL_AT}/g/r.git/info/refs?a=%zz"


def test_locate_without_url_when_path_is_outside_prefix_or_does_not_normalize():
    from codemie.service.integration_gateway.validate import locate

    route = CATALOGUE.route("i")
    assert locate(_request(raw_path="/elsewhere/x"), CATALOGUE) == (route, None)
    assert locate(_request(raw_path="/i/../x"), CATALOGUE) == (route, None)
    assert locate(_request(route_id="nope"), CATALOGUE) == (None, None)


# --- C4: the `/i/` route, generic validation before resolve, path entry after selection ----------------------------


def test_integration_route_validates_without_an_upstream_url():
    result = validate(_i("api/v4/projects"), CATALOGUE)
    assert isinstance(result, ValidatedRequest)
    assert result.route is CATALOGUE.route("i")
    assert result.remainder == f"{GL_AT}/api/v4/projects"
    assert not hasattr(result, "normalized_url")


def test_integration_route_leaves_method_overrides_to_the_type_checks():
    assert isinstance(validate(_i("g/r.git/info/refs", raw_query="_method=x"), CATALOGUE), ValidatedRequest)


def test_locate_on_the_integration_route_is_the_request_path():
    from codemie.service.integration_gateway.validate import locate

    route, url = locate(_i("api/v4/x", raw_query="a=1&b=2"), CATALOGUE)
    assert route is CATALOGUE.route("i")
    assert url == f"/i/{GL_AT}/api/v4/x?a=1&b=2"


def _selected(request: E5Request, catalogue: Catalogue = CATALOGUE):
    validated = validate(request, catalogue)
    assert isinstance(validated, ValidatedRequest)
    return _pick(request, validated, GITLAB, catalogue)


@pytest.mark.parametrize(("rest", "path_class"), [("api/v4/projects", "api"), ("g/sub/r.git/info/refs", "git")])
def test_selected_request_carries_the_api_route_as_its_path_class(rest, path_class):
    selected = _selected(_i(rest))
    assert isinstance(selected, SelectedRequest)
    assert selected.integration == GITLAB
    assert selected.rest == rest
    assert selected.path_class == path_class
    assert not hasattr(selected, "path_entry")


def test_private_token_header_on_an_integration_api_path_is_not_special():
    """One rule (§5.8): a GitLab `PRIVATE-TOKEN` header is not refused; only overrides and `Authorization` are ruled."""
    validated = validate(_i("api/v4/x", header_names=("PRIVATE-TOKEN",)), CATALOGUE)
    result = _pick(_i("api/v4/x", header_names=("PRIVATE-TOKEN",)), validated, GITLAB)
    assert isinstance(result, SelectedRequest)


def test_normalized_url_is_the_setting_origin_base_path_and_rest():
    selected = _selected(_i("api/v4/projects", raw_query="a=1"))
    assert selected.normalized_url == "https://git.example:8443/gl/api/v4/projects?a=1"


def test_normalized_url_omits_the_default_port_and_an_empty_base_path():
    request = _i("api/v4/x", at="h.example")
    validated = validate(request, CATALOGUE)
    root = gitlab("gl-1", "http://h.example")
    selected = _pick(request, validated, root)
    assert selected.normalized_url == "http://h.example/api/v4/x"


# --- One upstream: a prefixed integration's upstream is chosen once, from the matched entry -----------------------

_GH_ROOT = (Origin("https", "github.com"), "")
_GH_API = (Origin("https", "api.github.com"), "")
_GHE_ROOT = (Origin("https", "ghe.example"), "")
_GHE_API = (Origin("https", "ghe.example"), "/api/v3")
PREFIXED = github("gh-1", "https://github.com")
PREFIXED_SERVER = github("gh-1", "https://ghe.example")


@pytest.mark.parametrize(
    ("integration", "address", "upstream", "rest", "url"),
    [
        (
            PREFIXED,
            "api.github.com/repos/o/r",
            _GH_API,
            "repos/o/r",
            "https://api.github.com/repos/o/r",
        ),
        (
            PREFIXED_SERVER,
            "ghe.example/api/v3/repos/o/r",
            _GHE_API,
            "repos/o/r",
            "https://ghe.example/api/v3/repos/o/r",
        ),
        (
            PREFIXED,
            "github.com/o/r.git/info/refs",
            _GH_ROOT,
            "o/r.git/info/refs",
            "https://github.com/o/r.git/info/refs",
        ),
        (
            PREFIXED_SERVER,
            "ghe.example/o/r.git/info/refs",
            _GHE_ROOT,
            "o/r.git/info/refs",
            "https://ghe.example/o/r.git/info/refs",
        ),
        (
            PREFIXED,
            "github.com/api/r.git/info/refs",
            _GH_ROOT,
            "api/r.git/info/refs",
            "https://github.com/api/r.git/info/refs",
        ),
        (
            PREFIXED,
            "api.github.com/repos/o/r/info/refs",
            _GH_API,
            "repos/o/r/info/refs",
            "https://api.github.com/repos/o/r/info/refs",
        ),
        (
            PREFIXED_SERVER,
            "ghe.example/api/v3/repos/o/git-receive-pack",
            _GHE_API,
            "repos/o/git-receive-pack",
            "https://ghe.example/api/v3/repos/o/git-receive-pack",
        ),
    ],
    ids=["api", "api-server", "git", "git-server", "git-under-api-owner", "api-ending-in-info-refs", "api-server-pack"],
)
def test_select_path_on_a_two_origin_integration_carries_the_candidate_origin(
    integration, address, upstream, rest, url
):
    request = _request(raw_path=f"/i/{address}", raw_query=None)
    validated = validate(request, CATALOGUE)
    selected = _pick(request, validated, integration)
    assert isinstance(selected, SelectedRequest)
    assert (selected.origin, selected.base_path) == upstream
    assert selected.rest == rest
    assert selected.normalized_url == url


@pytest.mark.parametrize(
    ("integration", "address"),
    [
        (PREFIXED, "github.com/api/repos/o/r"),
        (PREFIXED_SERVER, "ghe.example/api/repos/o/r"),
    ],
    ids=["api-entry-at-git-address", "api-entry-at-git-address-server"],
)
def test_path_the_api_does_not_serve_at_the_candidate_origin_is_bad_path(integration, address):
    request = _request(raw_path=f"/i/{address}", raw_query=None)
    validated = validate(request, CATALOGUE)
    result = _pick(request, validated, integration)
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH


def test_setting_id_address_matches_no_candidate():
    """NG8: `/i/<setting id>/<rest>` is not an address."""
    request = _i("g/r.git/info/refs", at=GITLAB.setting_id)
    validated = validate(request, CATALOGUE)
    result = _pick(request, validated, GITLAB)
    assert isinstance(result, Deny) and result.reason is DenyReason.NO_INTEGRATION


def test_select_path_without_a_prefix_carries_the_setting_upstream():
    selected = _selected(_i("api/v4/projects"))
    assert (selected.origin, selected.base_path) == (Origin("https", "git.example", 8443), "/gl")
    assert selected.rest == "api/v4/projects"


@pytest.mark.parametrize("rest", ["secure/x", "", "api/v3/x"])
def test_path_the_api_does_not_route_is_bad_path(rest):
    result = _selected(_i(rest))
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH


def _public_pick(rest: str, host: str = "registry.example") -> SelectedRequest | Deny:
    from codemie.service.integration_gateway.candidates import PublicHost, candidate_at
    from codemie.service.integration_gateway.public_hosts import origin_of

    request = _i(rest, at=host)
    validated = validate(request, CATALOGUE)
    assert isinstance(validated, ValidatedRequest)
    owner = PublicHost(host, origin_of(host))
    matched = match([candidate_at(owner, owner.origin, owner.base_path)], validated.remainder)
    assert not isinstance(matched, Deny)
    candidate, matched_rest = matched
    return select_path(request, validated, candidate, matched_rest, CATALOGUE)


@pytest.mark.parametrize("rest", ["left-pad/-/left-pad-1.0.0.tgz", "", "secret/x"])
def test_public_host_serves_every_path_with_the_generic_http_class(rest):
    """A public host has no Api and no rule: every path is class api at its https root, with no classification."""
    from codemie.service.integration_gateway.candidates import PublicHost

    selected = _public_pick(rest)
    assert isinstance(selected, SelectedRequest)
    assert selected.path_class == "api"
    assert (selected.origin, selected.base_path) == (Origin("https", "registry.example"), "")
    assert selected.operation is None
    assert isinstance(selected.integration, PublicHost) and selected.integration.name == "registry.example"
    assert selected.normalized_url == f"https://registry.example/{rest}"


def test_public_host_on_a_port_keeps_the_port_in_the_upstream_url():
    selected = _public_pick("x", "registry.example:8443")
    assert isinstance(selected, SelectedRequest)
    assert selected.normalized_url == "https://registry.example:8443/x"


def test_public_host_still_refuses_a_method_override():
    from codemie.service.integration_gateway.candidates import PublicHost, candidate_at
    from codemie.service.integration_gateway.public_hosts import origin_of

    request = _i("x", at="registry.example", raw_query="_method=DELETE")
    validated = validate(request, CATALOGUE)
    owner = PublicHost("registry.example", origin_of("registry.example"))
    candidate = candidate_at(owner, owner.origin, "")
    result = select_path(request, validated, candidate, "x", CATALOGUE)
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH


def test_integration_is_served_by_its_api_without_any_rule():
    result = _selected(_i("api/v4/x"), Catalogue(CATALOGUE.routes))
    assert isinstance(result, SelectedRequest) and result.path_class == "api"


def test_method_override_on_a_git_path_is_bad_path_after_selection():
    result = _selected(_i("g/r.git/info/refs", raw_query="_method=x"))
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH
    assert "x" not in result.message.split()


def test_read_with_a_partial_body_on_a_git_path_is_bad_path_after_selection():
    result = _selected(_i("g/r.git/info/refs", body_prefix=PADDING, body_complete=False))
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH


# --- AC17 / C133: one caller-credential rule (§5.8), method overrides for every type --------------------------------

JIRA = jira("jr-1", "https://jira.example")
JIRA_CLOUD = jira("jc-1", "https://acme.atlassian.example", cloud=True)
JIRA_REST = "rest/api/2/issue/X"


def _jira_selected(integration: AllowedIntegration, **overrides):
    request = _jira_request(integration, **overrides)
    validated = validate(request, CATALOGUE)
    assert isinstance(validated, ValidatedRequest)
    return _pick(request, validated, integration)


def _jira_request(integration: AllowedIntegration, **overrides) -> E5Request:
    fields = {"route_id": "i", "raw_path": f"/i/{address(integration)}/{JIRA_REST}", "raw_query": None}
    fields.update(overrides)
    return _request(**fields)


@pytest.mark.parametrize("integration", [JIRA, JIRA_CLOUD], ids=["jira", "jira-cloud"])
@pytest.mark.parametrize(
    "overrides",
    [
        {"header_names": ("X-HTTP-Method-Override",)},
        {"header_names": ("x-http-method",)},
        {"header_names": ("X-Method-Override",)},
        {"raw_query": "_method=DELETE"},
        {"content_type": "application/x-www-form-urlencoded", "body_prefix": b"_method=DELETE"},
    ],
)
def test_method_override_on_a_jira_path_is_bad_path(integration, overrides):
    result = _jira_selected(integration, **overrides)
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH


@pytest.mark.parametrize("integration", [JIRA, JIRA_CLOUD], ids=["jira", "jira-cloud"])
@pytest.mark.parametrize(
    "overrides",
    [
        {"header_names": ("PRIVATE-TOKEN", "job-token")},
        {"raw_query": "private_token=x&job_token=y&access_token=z"},
        {"content_type": "application/json", "body_prefix": b'{"private_token": "x"}'},
    ],
)
def test_gitlab_credential_names_are_not_caller_credentials_on_a_jira_path(integration, overrides):
    assert isinstance(_jira_selected(integration, **overrides), SelectedRequest)


@pytest.mark.parametrize("rest", ["api/v4/projects", "g/r.git/info/refs"])
@pytest.mark.parametrize(
    "overrides",
    [{"header_names": ("X-HTTP-Method-Override",)}, {"raw_query": "_method=POST"}],
)
def test_method_override_on_a_gitlab_path_is_bad_path(rest, overrides):
    result = _selected(_i(rest, **overrides))
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH


@pytest.mark.parametrize("integration", [JIRA, JIRA_CLOUD], ids=["jira", "jira-cloud"])
def test_read_with_a_partial_body_on_a_jira_path_is_bad_path(integration):
    """The method-override scan covers the body for every type, so a body it saw only in part is refused too."""
    result = _jira_selected(integration, body_prefix=PADDING, body_complete=False)
    assert isinstance(result, Deny) and result.reason is DenyReason.BAD_PATH


def test_type_checks_use_the_lists_of_the_given_catalogue():
    """The lists come from the catalogue: a catalogue without them refuses neither name."""
    from codemie.service.integration_gateway.validate import type_checks

    bare = Catalogue(CATALOGUE.routes, CATALOGUE.rules)
    request = _i("api/v4/x", raw_query="_method=PUT", header_names=("X-HTTP-Method-Override",))
    assert type_checks(request, bare) is None
    assert isinstance(type_checks(request, CATALOGUE), Deny)


# --- Route, classify and the hardening downgrade ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("integration", "rest", "method", "overrides", "operation"),
    [
        (GITLAB, "api/v4/projects", "GET", {}, "read"),
        (GITLAB, "api/v4/projects", "POST", {}, "write"),
        (GITLAB, "g/r.git/git-upload-pack", "POST", {}, "read"),
        (GITLAB, "g/r.git/git-receive-pack", "POST", {}, "push"),
        (GITLAB, "g/r.git/git-upload-pac%6B", "POST", {}, "write"),
        (GITLAB, "g/r.git/git-receive-pac%6B", "POST", {}, "write"),
        (GITLAB, "g/r.git/git-upload-pack", "POST", {"body_complete": False}, "read"),
        (JIRA, "rest/api/2/search", "POST", {}, "read"),
        (JIRA, "rest/api/2/search", "POST", {"body_complete": False}, "write"),
        (JIRA, "rest/api/2/searc%68", "POST", {}, "write"),
    ],
    ids=[
        "get",
        "post",
        "upload-pack",
        "receive-pack",
        "escaped-upload-pack",
        "escaped-receive-pack",
        "partial-upload-pack",
        "jira-search",
        "partial-jira-search",
        "escaped-jira-search",
    ],
)
def test_selected_request_carries_the_api_classification_after_hardening(
    integration, rest, method, overrides, operation
):
    request = _i(rest, at=address(integration), method=method, **overrides)
    validated = validate(request, CATALOGUE)
    selected = _pick(request, validated, integration)
    assert isinstance(selected, SelectedRequest)
    assert selected.operation == operation
