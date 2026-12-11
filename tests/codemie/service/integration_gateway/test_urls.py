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

from codemie.service.integration_gateway import urls
from codemie.service.integration_gateway.callers import AllowedIntegration
from codemie.service.integration_gateway.candidates import candidates_of, host_of, match
from codemie.service.integration_gateway.catalogue import load_catalogue
from codemie.service.integration_gateway.contract.loader import contract_path, validator
from codemie.service.integration_gateway.types import Deny, DenyReason, E5Request
from codemie.service.integration_gateway.urls import (
    address_prefix,
    approval_url,
    audit_url,
    check_query,
    normalize_path,
    normalized_url,
    under_prefix,
    url_for_audit,
)
from codemie.service.integration_gateway.validate import ValidatedRequest, select_path
from codemie_integrations.values import ExtraOrigin, Origin
from tests.codemie.service.integration_gateway.integrations import github, gitlab

VECTORS = json.loads(contract_path("vectors/url.json").read_text())
CATALOGUE = load_catalogue()
PREFIX = CATALOGUE.route("i").prefix


def _integration(setting: dict) -> AllowedIntegration:
    """The vector's setting as its core Api; a `prefixed` setting's API origin is the Api's `api` extra."""
    default = {"https": 443, "http": 80}[setting["scheme"]]
    port = "" if setting["port"] == default else f":{setting['port']}"
    url = f"{setting['scheme']}://{setting['host']}{port}{setting['base_path']}"
    build = {"gitlab": gitlab, "github": github}[setting["integration_type"]]
    integration = build("42", url)
    if "prefixed" in setting:
        p = setting["prefixed"]
        extra = ExtraOrigin(p["segment"], Origin(p["scheme"], p["host"], p["port"]), p["base_path"])
        assert integration.api.upstream().extra(p["segment"]) == extra
    return integration


def _resolve(case: dict) -> tuple[str | None, str]:
    """Run one vector through the `/i/` route: (rest, the matched candidate's upstream URL) or (None, deny reason).

    The address picks the candidate (one per origin of the Api). A `prefixed` (two-origin) setting also needs its Api
    to serve the path at that origin; its vector's `rest` names a path at the API origin under the `segment` lead.
    """
    path = normalize_path(case["raw_path"])
    if isinstance(path, Deny):
        return None, path.reason.value
    query = check_query(case.get("raw_query"))
    if query is not None:
        return None, query.reason.value
    remainder = under_prefix(path, PREFIX)
    if remainder is None:
        return None, DenyReason.UNKNOWN_ROUTE.value
    setting = case["setting"]
    integration = _integration(setting)
    matched = match(candidates_of(integration), remainder)
    if isinstance(matched, Deny):
        return None, matched.reason.value
    candidate, rest = matched
    if "prefixed" not in setting:
        origin = candidate.origin
        base = f"{origin.scheme}://{host_of(origin)}{f':{origin.port}' if origin.port else ''}{candidate.base_path}/"
        return rest, normalized_url(base, rest, case.get("raw_query"))
    request = E5Request(
        header_names=(),
        body_prefix=b"",
        body_complete=True,
        caller_token=None,
        route_id="i",
        method="GET",
        raw_path=case["raw_path"],
        raw_query=case.get("raw_query"),
    )
    selected = select_path(request, ValidatedRequest(CATALOGUE.route("i"), remainder), candidate, rest, CATALOGUE)
    if isinstance(selected, Deny):
        return None, selected.reason.value
    upstream = integration.api.upstream()
    api_origin = (candidate.origin, candidate.base_path) != (upstream.primary, upstream.base_path)
    lead = f"{setting['prefixed']['segment']}/" if api_origin else ""
    return f"{lead}{selected.rest}", selected.normalized_url


def test_url_vectors_validate_against_schema():
    validator("vectors.schema.json#/$defs/url").validate(VECTORS)


def test_url_vectors_are_keyed_by_integration_setting_not_route():
    assert all("route" not in case and "setting" in case for case in VECTORS["cases"])


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_url_vector(case):
    rest, result = _resolve(case)
    expected = case["expected"]
    if "reason" in expected:
        assert rest is None
        assert result == expected["reason"]
    else:
        assert result == expected["url"]
    if "rest" in case:
        assert rest == case["rest"]


GITHUB_PREFIXED_CASES = {
    "github api on api.github.com",
    "github api on a GHE host",
    "github api path at the git address is not served",
    "github api path ending in info/refs at the api address reaches the api upstream",
    "github org-scoped api/info/refs stays on the git host",
    "github api/x/git-upload-pack stays on the git host",
    "github repos/o/r.git/git-receive-pack stays on the git host",
}


def test_github_prefixed_vectors_exist():
    names = {case["name"] for case in VECTORS["cases"] if case["setting"]["integration_type"] == "github"}
    assert names >= GITHUB_PREFIXED_CASES


def test_url_vectors_address_by_host_not_setting_id():
    """NG8: every vector inside the `/i/` route is a host address; the one id-form vector is `no_integration`."""
    id_form = [case for case in VECTORS["cases"] if case["raw_path"].startswith("/i/42/")]
    assert [case["expected"] for case in id_form] == [{"reason": "no_integration"}]


@pytest.mark.parametrize("name", ["split_setting_id", "upstream_for", "PrefixedBase", "SettingBase", "LeadBase"])
def test_setting_id_and_glob_upstream_helpers_are_gone(name):
    assert not hasattr(urls, name)


@pytest.mark.parametrize(
    ("scheme", "host", "port", "base_path", "expected"),
    [
        ("https", "GitLab.COM", 443, "", "gitlab.com/"),
        ("https", "gitlab.com", 443, "/A/b", "gitlab.com/A/b/"),
        ("https", "git.corp", 8443, "", "git.corp:8443/"),
        ("http", "git.corp", 80, "/g", "git.corp/g/"),
        ("http", "git.corp", 443, "", "git.corp:443/"),
        ("https", "git.corp", 80, "", "git.corp:80/"),
    ],
)
def test_address_prefix(scheme, host, port, base_path, expected):
    assert address_prefix(scheme, host, port, base_path) == expected


@pytest.mark.parametrize("raw", ["//g/x", "/%67/x"])
def test_prefix_check_on_normalized_path(raw):
    path = normalize_path(raw)
    assert under_prefix(path, "/g/") == "x"


def test_bad_path_deny_reason():
    result = normalize_path("/g/%2e%2e/x")
    assert isinstance(result, Deny)
    assert result.reason is DenyReason.BAD_PATH


def test_under_prefix_rejects_sibling_prefix():
    assert under_prefix("/gx/a", "/g/") is None


URL = "https://h.example/api/x?a=1&b=secret&flag"


@pytest.mark.parametrize(
    ("path_class", "hit", "expected"),
    [
        ("api", False, "https://h.example/api/x?a=***&b=***&***"),
        ("api", True, "https://h.example/api/x?a=***&b=***&***"),
        ("git", True, "https://h.example/api/x?a=***&b=***&***"),
        ("git", False, "https://h.example/api/x?a=***&b=***&***"),
        (None, False, "https://h.example/api/x?a=***&b=***&***"),
    ],
)
def test_url_for_audit_masks_query_values(path_class, hit, expected):
    assert url_for_audit(URL, path_class, credential_hit=hit) == expected


@pytest.mark.parametrize("name", ["private_token", "job_token", "access_token", "anything"])
def test_url_for_audit_keeps_only_git_protocol_values_on_the_git_class(name):
    """CR-001: an allowed git url keeps the `service` value and masks every other value, a caller token included."""
    url = f"https://h.example/g/r.git/info/refs?service=git-upload-pack&{name}=s3cret"
    assert url_for_audit(url, "git", credential_hit=False) == (
        f"https://h.example/g/r.git/info/refs?service=git-upload-pack&{name}=***"
    )


def test_url_for_audit_masks_a_bare_segment():
    assert url_for_audit("https://h.example/a?SECRETTOKEN", "api", credential_hit=True) == "https://h.example/a?***"


def test_audit_url_strips_userinfo():
    assert audit_url("https://user:pw@h.example/a?x=1", frozenset()) == "https://h.example/a?x=***"


def test_audit_url_is_redact_url_with_the_kept_names():
    assert audit_url("/i/x/y?a=1&b", frozenset()) == "/i/x/y?a=***&***"
    assert audit_url("https://h/g?service=s&x=1", frozenset({"service"})) == "https://h/g?service=s&x=***"


def test_audit_url_masks_a_quote_in_a_value_and_leaves_lookalike_paths():
    assert audit_url("https://h/a?a='&b=S", frozenset()) == "https://h/a?a=***&b=***"
    assert audit_url("https://h/repos/org/sk-learn/pulls", frozenset()) == "https://h/repos/org/sk-learn/pulls"
    assert audit_url("https://h/refs/heads/sk-123", frozenset()) == "https://h/refs/heads/sk-123"


@pytest.mark.parametrize("raw", ["http://[::1", "http://[", "://@", "?", "%", "a?%"])
def test_audit_url_never_raises(raw):
    assert isinstance(audit_url(raw, frozenset()), str)


def test_url_for_audit_without_query_is_unchanged():
    assert url_for_audit("https://h.example/a", "api", credential_hit=True) == "https://h.example/a"


def test_approval_url_drops_userinfo_and_query_values():
    result = approval_url("https://u:p@h/x?private_token=v&a=1")

    assert result == "https://h/x?private_token&a"
    assert "u:p@" not in result
    assert "v" not in result.split("?", 1)[1].replace("private_token", "")
    assert "1" not in result


_TOKEN_SHAPED = "glpat-" + "abcdefghij0123456789"

# Golden: the URL an approval binds, as the previous implementation produced it. Never edit to match new output.
APPROVAL_URL_GOLDEN = [
    ("https://u:p@h/x?a=1", "https://h/x?a"),
    ("https://us'er:p@h/x?a=1", "https://h/x?a"),
    ("https://h/x?a", "https://h/x"),
    ("https://h/x?a=1&b", "https://h/x?a"),
    ("https://h/x?service=git-receive-pack", "https://h/x?service"),
    ("https://h/x", "https://h/x"),
    ("https://h/x?a=1&&b=2", "https://h/x?a&b"),
    ("https://h/x?a=", "https://h/x?a"),
    ("https://h/x?=x", "https://h/x?"),
    (f"https://h/x?a={_TOKEN_SHAPED}", "https://h/x?a"),
    (f"https://h/x?{_TOKEN_SHAPED}", "https://h/x"),
    (f"https://h/x?{_TOKEN_SHAPED}=1", f"https://h/x?{_TOKEN_SHAPED}"),
]


@pytest.mark.parametrize(("url", "expected"), APPROVAL_URL_GOLDEN)
def test_approval_url_golden(url, expected):
    assert approval_url(url) == expected
