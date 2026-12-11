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

"""Caller's answer renderer: Allow/Deny by git-looking path, approval header, never Authorization on a deny."""

from __future__ import annotations

import json

import pytest

from codemie.service.integration_gateway.adapters.agentgateway.mapping import to_wire
from codemie.service.integration_gateway.contract.loader import validator
from codemie.service.integration_gateway.render import RETRY_AFTER_SECONDS, render
from codemie.service.integration_gateway.types import Allow, Deny, DenyReason, Upstream

GIT = "/i/gl-1/g/r.git/info/refs"
API = "/i/gl-1/api/v4/projects"


def _headers(answer) -> dict[str, str]:
    return {n.lower(): v for n, v in answer.headers}


def test_allow_carries_authorization_and_no_store():
    answer = render(Allow("Bearer abc"), GIT)
    assert answer.status == 200
    assert answer.body == b""
    assert answer.content_type is None
    assert answer.headers == (("Authorization", "Bearer abc"), ("Cache-Control", "no-store"))
    assert answer.upstream is None


def test_allow_carries_the_neutral_upstream_and_no_wire_header_for_it():
    upstream = Upstream("git.example", 8443, True, "/gl/api/v4/x?a=1")
    answer = render(Allow("Bearer abc", upstream), "/i/gl-1/api/v4/x")
    assert answer.upstream == upstream
    assert answer.headers == (("Authorization", "Bearer abc"), ("Cache-Control", "no-store"))


def test_allow_without_authorization_is_200_with_the_upstream_and_no_authorization():
    upstream = Upstream("git.example", 8443, True, "/gl/api/v4/x?a=1")
    answer = render(Allow(None, upstream), API)
    assert answer.status == 200
    assert answer.upstream == upstream
    assert answer.headers == (("Cache-Control", "no-store"),)
    wire = to_wire(answer)
    headers = _headers(wire)
    assert "authorization" not in headers
    assert headers["x-codemie-upstream"] == "git.example:8443"
    assert headers["x-codemie-tls"] == "true"
    assert headers["x-codemie-path"] == "/gl/api/v4/x?a=1"
    validator("e5.schema.json#/$defs/answer").validate(Allow(None, upstream).to_json())


@pytest.mark.parametrize("route", [GIT, API, None])
def test_policy_deny_is_403_without_authorization_or_retry_after(route):
    for reason in DenyReason:
        if reason in (DenyReason.UNAVAILABLE, DenyReason.INTERNAL):
            continue
        answer = render(Deny(reason, "nope"), route)
        assert answer.status == 403
        assert "authorization" not in _headers(answer)
        assert "retry-after" not in _headers(answer)


@pytest.mark.parametrize("reason", [DenyReason.UNAVAILABLE, DenyReason.INTERNAL])
@pytest.mark.parametrize("route", [GIT, API, None])
def test_unavailable_is_503_with_retry_after_and_no_authorization(route, reason):
    """AR-2: `internal` is not a policy deny either; both answer 503 with Retry-After."""
    answer = render(Deny(reason, "try again"), route)
    assert answer.status == 503
    assert answer.status != 403
    headers = _headers(answer)
    assert headers["retry-after"] == str(RETRY_AFTER_SECONDS)
    assert headers["cache-control"] == "no-store"
    assert "authorization" not in headers
    assert answer.upstream is None


def test_retry_after_is_a_small_whole_number_of_seconds():
    assert isinstance(RETRY_AFTER_SECONDS, int)
    assert 1 <= RETRY_AFTER_SECONDS <= 10


def test_unavailable_on_a_git_path_is_one_text_line():
    answer = render(Deny(DenyReason.UNAVAILABLE, "try again"), GIT)
    assert answer.content_type == "text/plain; charset=utf-8"
    assert answer.body.decode() == "unavailable: try again\n"


def test_push_waiting_for_approval_stays_403():
    answer = render(Deny(DenyReason.APPROVAL_REQUIRED, "needs approval", "ap-1"), "/i/gl-1/g/r.git/git-receive-pack")
    assert answer.status == 403


@pytest.mark.parametrize(("route", "ctype"), [(API, "application/json"), (None, "application/json")])
def test_deny_json_body(route, ctype):
    deny = Deny(DenyReason.WRITE_DENIED, "no writes", "ap-1")
    answer = render(deny, route)
    assert answer.content_type == ctype
    assert json.loads(answer.body) == deny.to_json()
    assert b" " not in answer.body.replace(b"no writes", b"")


@pytest.mark.parametrize(
    "raw_path",
    [
        "/i/gl-1/group/sub/repo.git/info/refs",
        "/i/gl-1/g/r.git/git-upload-pack",
        "/i/nope/g/r.git/git-receive-pack",
        "/unknown-route/g/r.git/git-receive-pack",
    ],
)
def test_deny_text_on_any_git_protocol_path_whatever_the_route(raw_path):
    answer = render(Deny(DenyReason.NO_INTEGRATION, "m"), raw_path)
    assert answer.content_type == "text/plain; charset=utf-8"
    assert answer.body.decode() == "no_integration: m\n"


@pytest.mark.parametrize(
    "raw_path",
    ["/i/gl-1/api/v4/projects/1/repository/files/info", "/i/gl-1/api/v4/x/git-upload-pack-x", "/i/gl-1/info/refs/x"],
)
def test_deny_json_on_a_path_that_only_resembles_git(raw_path):
    assert render(Deny(DenyReason.BAD_PATH, "m"), raw_path).content_type == "application/json"


def test_deny_text_on_git_route():
    answer = render(Deny(DenyReason.APPROVAL_REQUIRED, "needs approval", "ap-1"), GIT)
    assert answer.content_type == "text/plain; charset=utf-8"
    assert answer.body.decode() == "approval_required: needs approval (approval_id: ap-1)\n"
    plain = render(Deny(DenyReason.REVOKED, "gone"), GIT)
    assert plain.body.decode() == "revoked: gone\n"


def test_deny_utf8_not_escaped():
    answer = render(Deny(DenyReason.INTERNAL, "ошибка"), API)
    assert "ошибка".encode() in answer.body


def test_approval_header_only_when_set():
    with_id = render(Deny(DenyReason.APPROVAL_REQUIRED, "m", "ap-9"), API)
    assert _headers(with_id)["x-codemie-approval-id"] == "ap-9"
    without = render(Deny(DenyReason.APPROVAL_REQUIRED, "m"), API)
    assert "x-codemie-approval-id" not in _headers(without)


def test_deny_is_not_cached():
    assert _headers(render(Deny(DenyReason.REVOKED, "m"), None))["cache-control"] == "no-store"


@pytest.mark.parametrize("approval_id", [None, "ap-1"])
def test_rendered_and_wire_json_validate_against_e5(approval_id):
    for reason in DenyReason:
        deny = Deny(reason, "m", approval_id)
        validator("e5.schema.json#/$defs/answer").validate(deny.to_json())
        body = json.loads(render(deny, API).body)
        validator("e5.schema.json#/$defs/deny_body").validate(body)
    validator("e5.schema.json#/$defs/answer").validate(Allow("Bearer x").to_json())
