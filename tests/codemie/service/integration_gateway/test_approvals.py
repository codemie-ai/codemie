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

"""Approval bindings and the core approval gate: lifetimes, partial bodies, consume."""

from __future__ import annotations

import hashlib
import inspect
from datetime import UTC, datetime, timedelta

import pytest

from codemie.service.integration_gateway.approvals import (
    ApprovalDisplay,
    ApprovalRef,
    BodyBinding,
    GitPushBinding,
    Granted,
    PartialBodyBinding,
    api_write_binding,
    gate,
)
from codemie.service.integration_gateway.git_push import PROBE
from codemie.service.integration_gateway.types import Deny, DenyReason

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
URL = "https://gitlab.example.com/api/v4/projects/1/issues"


class StubSink:
    """Answers a still-valid approved row when `approved_at` is set (validity is the store's), else a new pending."""

    def __init__(self, approved_at: datetime | None = None) -> None:
        self.approved_at = approved_at
        self.find_calls: list[object] = []
        self.displays: list[ApprovalDisplay | None] = []
        self.claim_calls: list[tuple[str, str | None]] = []

    async def find_or_create(self, binding, display=None) -> ApprovalRef:
        self.find_calls.append(binding)
        self.displays.append(display)
        if self.approved_at is not None:
            return ApprovalRef("ap-old", "approved")
        return ApprovalRef("ap-new", "pending")

    async def claim(self, approval_id, request_id):
        self.claim_calls.append((approval_id, request_id))
        return None


def _body() -> BodyBinding:
    return BodyBinding("s1", "POST", URL, "ab" * 32)


def _push() -> GitPushBinding:
    return GitPushBinding("s1", "g/r", {"refs/heads/a": "1" * 40})


def test_api_write_binding_partial_is_never_hashed():
    b = api_write_binding("s1", "POST", URL, b"abc", False)
    assert isinstance(b, PartialBodyBinding)
    assert b.body_inspected is False
    assert not hasattr(b, "body_sha256")


def test_api_write_binding_complete_hashes_body():
    b = api_write_binding("s1", "POST", URL, b"abc", True)
    assert isinstance(b, BodyBinding)
    assert b.body_sha256 == hashlib.sha256(b"abc").hexdigest()


def test_binding_lifetimes_and_single_use():
    assert (GitPushBinding.LIFETIME, GitPushBinding.single_use) == (timedelta(minutes=15), False)
    assert (BodyBinding.LIFETIME, BodyBinding.single_use) == (timedelta(minutes=15), True)
    assert (PartialBodyBinding.LIFETIME, PartialBodyBinding.single_use) == (timedelta(minutes=5), True)


def test_read_classified_binding_scopes_as_http_read():
    from codemie.service.integration_gateway.approvals import binding_scope, lifetime_of

    empty = hashlib.sha256(b"").hexdigest()
    full = BodyBinding("s1", "GET", URL, empty, "read")
    scope = binding_scope(full)
    assert scope["binding_kind"] == "http_read"
    assert (scope["method"], scope["url"], scope["body_sha256"]) == ("GET", URL, empty)
    assert lifetime_of(scope) == timedelta(minutes=15)
    assert full.single_use is True
    partial = PartialBodyBinding("s1", "GET", URL, "read")
    assert binding_scope(partial)["binding_kind"] == "http_read"
    assert lifetime_of(binding_scope(partial)) == timedelta(minutes=5)


def test_write_binding_stays_http_write_by_default():
    from codemie.service.integration_gateway.approvals import BINDING_KINDS, binding_scope

    assert BodyBinding("s1", "POST", URL, "ab" * 32).classification == "write"
    assert binding_scope(_body())["binding_kind"] == "http_write"
    assert binding_scope(_push())["binding_kind"] == "git_push"
    assert "http_read" in BINDING_KINDS


def test_git_push_binding_is_hashable():
    assert hash(_push()) == hash(_push())
    assert _push() == _push()


@pytest.mark.asyncio
async def test_not_asking_with_body_binding_skips_sink():
    sink = StubSink()
    assert await gate(_body(), False, False, sink) == Granted(None, False)
    assert sink.find_calls == []


@pytest.mark.asyncio
async def test_not_asking_with_unsafe_partial_binding_needs_approval():
    sink = StubSink()
    result = await gate(PartialBodyBinding("s1", "POST", URL), False, False, sink)
    assert isinstance(result, Deny)
    assert result.reason == DenyReason.APPROVAL_REQUIRED
    assert result.approval_id == "ap-new"
    assert "not fully inspected" in result.message


@pytest.mark.asyncio
async def test_not_asking_with_safe_partial_binding_is_granted_without_sink():
    sink = StubSink()
    assert await gate(PartialBodyBinding("s1", "POST", URL, "read"), False, True, sink) == Granted(None, False)
    assert sink.find_calls == []


@pytest.mark.asyncio
async def test_asking_with_safe_partial_binding_says_the_body_was_not_inspected():
    sink = StubSink()
    result = await gate(PartialBodyBinding("s1", "POST", URL, "read"), True, True, sink)
    assert isinstance(result, Deny) and result.reason == DenyReason.APPROVAL_REQUIRED
    assert "not fully inspected" in result.message


@pytest.mark.asyncio
@pytest.mark.parametrize("is_safe", [False, True])
async def test_no_valid_approved_row_yields_new_pending_approval(is_safe):
    binding = _body()
    sink = StubSink()
    result = await gate(binding, True, is_safe, sink)
    assert isinstance(result, Deny)
    assert result.reason == DenyReason.APPROVAL_REQUIRED and result.approval_id == "ap-new"


@pytest.mark.asyncio
async def test_gate_passes_the_display_next_to_the_binding():
    binding = _body()
    display = ApprovalDisplay(tool_call_id="toolu_1", request={"method": "POST", "url": URL})
    shown, bare = StubSink(), StubSink()
    assert await gate(binding, True, False, shown, display=display) == await gate(binding, True, False, bare)
    assert (shown.find_calls, shown.displays) == ([binding], [display])
    assert (bare.find_calls, bare.displays) == ([binding], [None])


@pytest.mark.asyncio
async def test_fresh_approved_body_binding_is_granted_with_consume():
    sink = StubSink(approved_at=NOW - timedelta(minutes=1))
    assert await gate(_body(), True, False, sink) == Granted("ap-old", True)


@pytest.mark.asyncio
async def test_approved_push_is_granted_and_never_consumed():
    sink = StubSink(approved_at=NOW - timedelta(minutes=1))
    granted = await gate(_push(), True, False, sink)
    assert granted == Granted("ap-old", False)
    assert sink.claim_calls == []


def test_binding_kinds_are_the_scope_kinds():
    from codemie.service.integration_gateway.approvals import BINDING_KINDS, binding_scope

    bindings = (
        _push(),
        _body(),
        PartialBodyBinding("s1", "POST", URL),
        BodyBinding("s1", "GET", URL, "ab" * 32, "read"),
    )
    kinds = {binding_scope(b)["binding_kind"] for b in bindings}
    assert kinds == set(BINDING_KINDS)


def test_gate_takes_the_ask_verdict_not_a_write_mode():
    assert list(inspect.signature(gate).parameters) == ["binding", "ask", "is_safe", "sink", "display"]


def _lazy(result):
    calls: list[int] = []

    def factory():
        calls.append(1)
        return result

    return factory, calls


@pytest.mark.asyncio
async def test_lazy_binding_not_asking_never_calls_factory():
    factory, calls = _lazy(_push())
    assert await gate(factory, False, False, StubSink()) == Granted(None, False)
    assert calls == []


@pytest.mark.asyncio
async def test_lazy_binding_asking_calls_factory_once_and_uses_binding():
    factory, calls = _lazy(_push())
    sink = StubSink(approved_at=NOW - timedelta(minutes=1))
    assert await gate(factory, True, False, sink) == Granted("ap-old", False)
    assert calls == [1]
    assert sink.find_calls == [_push()]


@pytest.mark.asyncio
async def test_lazy_binding_deny_is_returned_without_sink():
    denial = Deny(DenyReason.WRITE_DENIED, "unbindable")
    factory, _ = _lazy(denial)
    sink = StubSink()
    assert await gate(factory, True, False, sink) == denial
    assert sink.find_calls == []


@pytest.mark.asyncio
async def test_lazy_binding_probe_grants_without_sink():
    factory, _ = _lazy(PROBE)
    sink = StubSink()
    assert await gate(factory, True, False, sink) == Granted(None, False)
    assert sink.find_calls == []


def test_gate_is_a_coroutine_without_deadline():
    assert inspect.iscoroutinefunction(gate)
    assert "deadline" not in inspect.signature(gate).parameters


def test_consume_seam_is_replaced_by_claim():
    from codemie.service.integration_gateway import approvals

    assert not hasattr(approvals, "consume_granted")
    assert not hasattr(approvals.ApprovalSink, "consume")
    for method in (approvals.ApprovalSink.claim, approvals.ApprovalClaim.commit, approvals.ApprovalClaim.rollback):
        assert inspect.iscoroutinefunction(method), method


def test_lifetime_of_is_the_binding_lifetime_of_its_scope():
    from codemie.service.integration_gateway.approvals import binding_scope, lifetime_of

    for binding in (_push(), _body(), PartialBodyBinding("s1", "POST", URL)):
        assert lifetime_of(binding_scope(binding)) == binding.LIFETIME


def test_gate_takes_no_clock():
    assert "now" not in inspect.signature(gate).parameters


class _EndedSink:
    """A sink whose caller has ended: it answers the refusal itself."""

    async def find_or_create(self, binding, display=None):
        return Deny(DenyReason.REVOKED, "caller is no longer active")

    async def claim(self, approval_id, request_id):
        raise AssertionError("never claimed")


@pytest.mark.asyncio
async def test_a_sink_refusal_is_the_answer():
    """AR-20: a sink that finds its caller ended answers `revoked`, not an internal error."""
    binding = BodyBinding("i", "POST", URL, "0" * 64)

    result = await gate(binding, True, False, _EndedSink())

    assert result == Deny(DenyReason.REVOKED, "caller is no longer active")


def test_approval_ref_carries_no_decision_time():
    """AR-22: validity is the store's; the gate reads the id and state only."""
    assert set(inspect.signature(ApprovalRef).parameters) == {"id", "state"}


def test_binding_scope_unchanged_for_plain_url():
    from codemie.service.integration_gateway.approvals import binding_scope

    binding = BodyBinding("s1", "POST", "https://h.example/api/v4/x?private_token=v&a=1", "ab" * 32)

    assert binding_scope(binding) == {
        "binding_kind": "http_write",
        "integration": "s1",
        "method": "POST",
        "url": "https://h.example/api/v4/x?private_token&a",
        "body_inspected": True,
        "body_sha256": "ab" * 32,
        "query_sha256": "a7742ceaf8ac80ae19a19e3a83e1f1c396022351697dcbb14cda4207f33c1c21",
    }
