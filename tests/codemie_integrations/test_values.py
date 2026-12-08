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

"""Core values: secrets stay out of repr and str, refusals carry no URL or secret, origins normalize."""

import dataclasses

import pytest

from codemie_integrations.values import (
    NO_SECRET_MARKER,
    ApiRequest,
    ConsentRequired,
    CredentialFacts,
    CredentialNeeds,
    CredentialPlan,
    ExtraOrigin,
    Operation,
    Origin,
    Refusal,
    Upstream,
    has_dot_segment,
    parse_base_url,
    request_path_allowed,
    require_secret,
)

# Built at run time so the secret scanner does not read the fake value as a real token.
SECRET = "glpat-" + "x" * 20


def test_credential_plan_repr_and_str_hide_secret_values():
    plan = CredentialPlan.bearer(SECRET)

    for text in (repr(plan), str(plan), f"{plan}", f"{plan!r}"):
        assert SECRET not in text
        assert "Authorization" in text


def test_credential_plan_basic_hides_username_and_password():
    plan = CredentialPlan.basic("jira-user@example.com", SECRET)

    assert SECRET not in repr(plan)
    assert "jira-user" not in repr(plan)
    assert plan.header("Authorization").startswith("Basic ")


def test_credential_plan_keeps_the_values_for_the_adapter():
    plan = CredentialPlan(headers=(("X-Api-Key", SECRET),), query=(("key", SECRET),))

    assert plan.header("x-api-key") == SECRET
    assert dict(plan.query) == {"key": SECRET}
    assert plan.kinds() == frozenset({"X-Api-Key", "query:key"})
    assert SECRET not in repr(plan)


def test_credential_plan_bearer_kind_is_authorization():
    assert CredentialPlan.bearer(SECRET).kinds() == frozenset({"Authorization"})


def test_credential_plan_is_frozen():
    plan = CredentialPlan.bearer(SECRET)
    with pytest.raises(dataclasses.FrozenInstanceError):
        plan.headers = ()  # type: ignore[misc]


def test_consent_required_repr_and_str_hide_detail():
    consent = ConsentRequired(provider="gitlab", integration_id="setting-1", detail=f"refresh failed: {SECRET}")

    for text in (repr(consent), str(consent)):
        assert SECRET not in text
        assert "gitlab" in text
    assert consent.detail.endswith(SECRET)


@pytest.mark.parametrize(
    "reason",
    [
        "cannot reach https://gitlab.example.com",
        "host gitlab.example.com refused",
        "user someone@example.com",
        f"bad token {SECRET}",
        "header Bearer abc",
        "ghp_abcdefghij is wrong",
        "aGVsbG8gd29ybGQgdGhpcyBpcyBhIHNlY3JldA",
        "",
    ],
)
def test_refusal_rejects_url_like_or_secret_like_reason(reason):
    with pytest.raises(ValueError):
        Refusal(reason)


@pytest.mark.parametrize(
    "reason",
    [
        "url scheme must be http or https",
        "github enterprise cloud host is not a supported integration",
        "jira cloud setting has no username",
        "token is a no-secret marker",
    ],
)
def test_refusal_accepts_plain_reasons(reason):
    assert Refusal(reason).reason == reason


def test_origin_normalizes_scheme_host_and_default_port():
    assert Origin("HTTPS", "GitLab.Example.COM", 443) == Origin("https", "gitlab.example.com")
    assert Origin("http", "h.example", 80) == Origin("http", "h.example", None)
    assert Origin("https", "h.example", 8443).port == 8443
    assert Origin("https", "h.example", 8443).url() == "https://h.example:8443"
    assert Origin("https", "h.example").url() == "https://h.example"
    assert Origin("https", "::1").url() == "https://[::1]"
    assert Origin("https", "[::1]") == Origin("https", "::1")


def test_origin_rejects_bad_scheme_or_empty_host():
    with pytest.raises(ValueError):
        Origin("ftp", "h.example")
    with pytest.raises(ValueError):
        Origin("https", "")


def test_parse_base_url_gives_origin_and_base_path():
    assert parse_base_url("https://Host.Example:443/gitlab/") == (Origin("https", "host.example"), "/gitlab")
    assert parse_base_url("http://host.example") == (Origin("http", "host.example"), "")
    assert parse_base_url("https://host.example:8443//a//b") == (Origin("https", "host.example", 8443), "/a/b")


@pytest.mark.parametrize(
    "url",
    [
        "ftp://host.example",
        "host.example/path",
        "https://",
        "https://user:pw@host.example",
        "https://host.example/#frag",
        "https://host.example:notaport",
        "https://host.example/a/../b",
        "https://host.example/a/%2e%2e/b",
    ],
)
def test_parse_base_url_refuses_bad_urls(url):
    result = parse_base_url(url)
    assert isinstance(result, Refusal)
    assert "host.example" not in result.reason


def test_upstream_lists_all_origins_and_finds_extras():
    web = Origin("https", "ghe.corp.example")
    upstream = Upstream(primary=web, extras=(ExtraOrigin("api", web, "/api/v3"),))

    assert upstream.origins() == (web, web)
    assert upstream.extra("api") == ExtraOrigin("api", web, "/api/v3")
    assert upstream.extra("missing") is None


def test_request_and_operation_shapes():
    request = ApiRequest("POST", "/rest/api/2/search", "jql=x")
    assert (request.method, request.path, request.query) == ("POST", "/rest/api/2/search", "jql=x")
    assert {f.name for f in dataclasses.fields(ApiRequest)} == {"method", "path", "query"}

    operation = Operation("read")
    assert operation.is_read and operation.action is None and operation.resource is None
    assert not Operation("push").is_read
    with pytest.raises(ValueError):
        Operation("delete")  # type: ignore[arg-type]


def test_credential_needs_default_is_nothing_and_facts_default_empty():
    assert CredentialNeeds() == CredentialNeeds.NONE
    assert not CredentialNeeds.NONE.any()
    assert CredentialFacts() == CredentialFacts(method=None, path=None)


def test_require_secret_refuses_the_marker_and_blanks():
    assert require_secret(SECRET, "token") == SECRET
    for value in (NO_SECRET_MARKER, "", None, "   "):
        refusal = require_secret(value, "token")
        assert isinstance(refusal, Refusal)
        assert "token" in refusal.reason


@pytest.mark.parametrize(
    "path",
    ["/rest/api/2/myself", "rest/api/2/search%20x", "/a//b", "/", "", "/v1.0/x.y", "/%41"],
)
def test_request_path_allowed_accepts_normal_paths(path):
    assert request_path_allowed(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "/..",
        "/a/../b",
        "/a/./b",
        "/a/%2e%2e/b",
        "/a/%2E/b",
        "/a/.%2e/b",
        "/a;x",
        "/a%2fb",
        "/a%2Fb",
        "/a%5cb",
        "/a%5Cb",
    ],
)
def test_request_path_allowed_refuses_escaping_paths(path):
    assert request_path_allowed(path) is False


@pytest.mark.parametrize("path", ["/a/./b", "/a/..", "/a/%2e%2E/b", "../x"])
def test_has_dot_segment_flags_dot_segments(path):
    assert has_dot_segment(path) is True


@pytest.mark.parametrize("path", ["/a/b", "/a/b%20c", "/a/.hidden", "/a/b..c"])
def test_has_dot_segment_passes_ordinary_paths(path):
    assert has_dot_segment(path) is False
