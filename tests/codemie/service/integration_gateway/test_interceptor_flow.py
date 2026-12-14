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

"""Interceptor-shaped flows: an agentgateway request (`/i/<host>/<path>`, egress JWT, `X-Tool-Call-Id`) goes through
mapping, decide, the decision hook and the audit writer as one flow, and is decided exactly as the explicit request.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import pytest

from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.codeminions import gateway_approvals as ga
from codemie.service.integration_gateway.adapters.agentgateway.mapping import (
    CALLER_TOKEN_HEADER,
    ORIG_PATH_HEADER,
    PARTIAL_BODY_HEADER,
    REQUEST_ID_HEADER,
    ROUTE_HEADER,
    TOOL_CALL_ID_HEADER,
    to_e5,
)
from codemie.service.integration_gateway.types import Allow, Deny, DenyReason, E5Request
from tests.codemie.service.integration_gateway.test_decide import (
    BODY,
    GL_AT,
    REGISTRY_AT,
    TARBALL,
    TOKEN,
    Setup,
    _i_setup,
    _kinds_setup,
)

SESSION = "sess-1"
TOOL_CALL = "toolu_1"
ALLOW = "allow"
INTEGRATION_PATH = f"/i/{GL_AT}/api/v4/projects?search=findme"
PUBLIC_PATH = f"/i/{REGISTRY_AT}/{TARBALL}"
UNKNOWN_PATH = "/i/unknown.example/api/v4/projects"


@dataclass(frozen=True)
class Case:
    make_setup: Callable[[], Setup]
    path: str
    method: str
    expect: Any  # ALLOW or the DenyReason the decision must carry
    body: bytes = b""
    chat: bool = True  # whether the session hook appends a gateway.decision event in the work phase


def _public(**kw) -> Setup:
    """Public hosts on the fast lane, as production wires them."""
    return _kinds_setup(fast_lane=True, **kw)


CASES = {
    "integration-allow": Case(_i_setup, INTEGRATION_PATH, "GET", ALLOW),
    "public-get-allow": Case(_public, PUBLIC_PATH, "GET", ALLOW, chat=False),
    "public-head-allow": Case(_public, PUBLIC_PATH, "HEAD", ALLOW, chat=False),
    "public-post-write-denied": Case(_public, PUBLIC_PATH, "POST", DenyReason.WRITE_DENIED, body=BODY),
    "approval-required": Case(
        lambda: _public(policy=ToolCallPolicy.ASK_FOR_APPROVAL, sink_state="pending"),
        PUBLIC_PATH,
        "GET",
        DenyReason.APPROVAL_REQUIRED,
    ),
    "unknown-host": Case(_i_setup, UNKNOWN_PATH, "GET", DenyReason.NO_INTEGRATION),
    "bad-caller": Case(
        lambda: Setup(result=Deny(DenyReason.INVALID_CALLER, "bad token")),
        INTEGRATION_PATH,
        "GET",
        DenyReason.INVALID_CALLER,
        chat=False,
    ),
}


def _interceptor(case: Case, *, tool_headers: tuple[str, ...] = (TOOL_CALL,)) -> E5Request:
    """The request as agentgateway's ext_authz hands it to the mapping, with `tool_headers` as the step-id headers."""
    headers = [
        (CALLER_TOKEN_HEADER, TOKEN),
        (ROUTE_HEADER, "i"),
        (ORIG_PATH_HEADER, case.path),
        (REQUEST_ID_HEADER, "req-1"),
        (PARTIAL_BODY_HEADER, "false"),
    ]
    headers += [(TOOL_CALL_ID_HEADER, value) for value in tool_headers]
    return to_e5(headers, case.body, wire_method=case.method)


def _explicit(case: Case, *, tool_call_id: str | None = TOOL_CALL) -> E5Request:
    """The same request as an explicit `/i/` call, built without the mapping."""
    raw_path, _, query = case.path.partition("?")
    return E5Request(
        header_names=(),
        body_prefix=case.body,
        body_complete=True,
        caller_token=TOKEN,
        route_id="i",
        method=case.method,
        raw_path=raw_path,
        raw_query=query or None,
        request_id="req-1",
        tool_call_id=tool_call_id,
    )


@pytest.fixture
def chat(monkeypatch) -> list[tuple[str, str, dict]]:
    """Captures the `gateway.decision` chat events the real session hook appends."""
    events: list[tuple[str, str, dict]] = []

    async def append(session_id, kind, payload, **_):
        events.append((session_id, kind, payload))

    monkeypatch.setattr(ga, "append_backend_event", append)
    return events


def _row(r) -> tuple:
    return (
        r.decision,
        r.reason,
        r.route,
        r.method,
        r.url,
        r.approval_id,
        r.request_id,
        r.credential_id,
        r.tool_call_id,
    )


async def _decide(case: Case, request: E5Request, chat: list) -> dict[str, Any]:
    """Runs one request through decide, the session hook and the audit writer; returns what each step produced."""
    chat.clear()
    s = case.make_setup()
    s.kind.hook = ga.SessionDecisionHook(SESSION, "work")
    result, _ = await s.decider.decide(request)
    await s.decider.aclose()
    return {
        "result": result,
        "audit": [(strict, [_row(r) for r in records]) for records, strict, _ in s.audit.calls],
        "chat": list(chat),
    }


def _decided(result) -> object:
    return ALLOW if isinstance(result, Allow) else result.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(CASES))
async def test_interceptor_request_is_decided_like_the_explicit_request(name, chat):
    case = CASES[name]
    interceptor = _interceptor(case)
    explicit = _explicit(case)
    assert interceptor == replace(explicit, header_names=interceptor.header_names)

    got = await _decide(case, interceptor, chat)
    want = await _decide(case, explicit, chat)

    assert _decided(got["result"]) == case.expect
    assert got == want
    assert bool(got["audit"]), "every decision writes at least one audit row"
    assert bool(got["chat"]) is case.chat
    for _, _, payload in got["chat"]:
        assert payload["parent_id"] == TOOL_CALL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_headers",
    [(), (TOOL_CALL, "toolu_2"), ("a" * 129,), ("a b",)],
    ids=["missing", "repeated", "129-char", "malformed"],
)
@pytest.mark.parametrize("name", ["integration-allow", "public-post-write-denied", "unknown-host"])
async def test_a_bad_step_id_changes_no_decision_and_leaves_the_step_id_empty(name, tool_headers, chat):
    case = CASES[name]
    interceptor = _interceptor(case, tool_headers=tool_headers)
    explicit = _explicit(case, tool_call_id=None)
    assert interceptor.tool_call_id is None

    got = await _decide(case, interceptor, chat)
    want = await _decide(case, explicit, chat)

    assert _decided(got["result"]) == case.expect
    assert got == want
    for _, rows in got["audit"]:
        assert all(row[-1] is None for row in rows)
    for _, _, payload in got["chat"]:
        assert payload["parent_id"] is None
