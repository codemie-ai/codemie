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

"""Lanes: the address alone picks the fast lane (an `allow` row's host) or the integration lane, each with its bound."""

from __future__ import annotations

import asyncio
import dataclasses
import time

import pytest

from codemie.service.codeminions import gateway_approvals as ga
from codemie.service.integration_gateway import decide as decide_module
from codemie.service.integration_gateway.callers import CallerKinds
from codemie.service.integration_gateway.decide import Decider
from codemie.service.integration_gateway.lanes import Lane, LaneName
from codemie.service.integration_gateway.public_hosts import PublicHostGroups
from codemie.service.integration_gateway.render import render
from codemie.service.integration_gateway.seams import DecisionNote
from codemie.service.integration_gateway.types import Allow, DecisionKind, Deny, DenyReason, Upstream
from codemie.service.integration_gateway.validate import address_of
from tests.codemie.service.integration_gateway.integrations import gitlab
from tests.codemie.service.integration_gateway.test_decide import (
    CATALOGUE,
    DEFAULT,
    KIND,
    NOW,
    PUBLIC_GROUPS,
    REGISTRY_AT,
    TARBALL,
    FakeAudit,
    FakeHook,
    FakeKind,
    FakeReleaser,
    FakeSink,
    FakeVerifier,
    Recorder,
    _i,
    _request,
)

UNDER_PUBLIC_HOST = gitlab("gl-under", "https://registry.example/private/team")
NPM_GROUPS = PublicHostGroups.of([("npm", ["registry.npmjs.org"])])


class LaneKind(FakeKind):
    """Records the lane each resolve was asked for."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.lanes: list[LaneName] = []

    async def resolve(self, identity, *, lane):
        self.lanes.append(lane)
        return await super().resolve(identity, lane=lane)


class LaneSetup:
    def __init__(
        self,
        *,
        max_in_flight=4,
        fast_slots=4,
        wait_seconds=0.0,
        fast=True,
        fast_audit=None,
        catalogue=CATALOGUE,
        public_hosts=PUBLIC_GROUPS,
        **verifier_kw,
    ) -> None:
        self.rec = Recorder()
        self.audit = FakeAudit()
        self.fast_audit = fast_audit or FakeAudit()
        self.sink = FakeSink(self.rec)
        self.verifier = FakeVerifier(self.rec, **verifier_kw)
        self.kind = LaneKind(self.rec, self.sink)
        self.releaser = FakeReleaser(self.rec)
        kinds = CallerKinds()
        kinds.register(KIND, self.kind)
        self.fast_slots = asyncio.Semaphore(fast_slots)
        self.fast = Lane(LaneName.FAST, self.fast_slots, wait_seconds, self.fast_audit)
        self.decider = Decider(
            catalogue=catalogue,
            verifier=self.verifier,
            kinds=kinds,
            releaser=self.releaser,
            audit=self.audit,
            max_in_flight=max_in_flight,
            clock=lambda: NOW,
            public_hosts=lambda: public_hosts,
            fast_lane=self.fast if fast else None,
        )


def _registry(at: str = REGISTRY_AT, **overrides):
    return _i(TARBALL, at=at, **overrides)


def _reason(result) -> DenyReason:
    assert isinstance(result, Deny)
    return result.reason


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


# --- AC1: the lane is the address's ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "expected"),
    [
        (REGISTRY_AT, REGISTRY_AT),
        ("REGISTRY.Example/npm", "REGISTRY.Example/npm"),
        ("registry.example:443/npm", "registry.example:443/npm"),
        ("%72egistry%2Eexample//npm", REGISTRY_AT),
    ],
)
def test_address_of_is_the_remainder_validation_reads(at, expected):
    assert address_of(_registry(at=at), CATALOGUE) == f"{expected}/{TARBALL}"


@pytest.mark.parametrize(
    "overrides",
    [
        {"raw_path": "/x/registry.example/npm/a"},
        {"raw_path": "/i/registry.example/%zz"},
        {"raw_path": None},
        {"route_id": "nope"},
    ],
)
def test_address_of_is_none_when_any_step_fails(overrides):
    assert address_of(_request(**overrides), CATALOGUE) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "at", [REGISTRY_AT, "REGISTRY.EXAMPLE/npm", "registry.example:443/npm", "%72egistry.example/npm"]
)
async def test_a_request_on_a_public_host_goes_to_the_fast_lane(at):
    s = LaneSetup()
    result, _ = await s.decider.decide(_registry(at=at))
    assert isinstance(result, Allow) and result.authorization is None
    assert s.kind.lanes == [LaneName.FAST]
    assert len(s.fast_audit.calls) == 1
    assert s.audit.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_factory",
    [
        lambda: _request(),  # an integration host
        lambda: _request(raw_path="/i/registry.example/%zz"),  # cannot be parsed
        lambda: _request(raw_path="/x/registry.example/npm/a"),  # outside /i/
        lambda: _request(route_id="nope"),
    ],
)
async def test_every_other_request_goes_to_the_integration_lane(request_factory):
    s = LaneSetup()
    await s.decider.decide(request_factory())
    assert len(s.audit.calls) == 1
    assert s.fast_audit.calls == []
    assert s.kind.lanes in ([], [LaneName.INTEGRATION])


@pytest.mark.asyncio
async def test_without_a_fast_lane_a_public_host_request_stays_on_the_integration_lane():
    s = LaneSetup(fast=False)
    result, _ = await s.decider.decide(_registry())
    assert isinstance(result, Allow)
    assert s.kind.lanes == [LaneName.INTEGRATION]
    assert len(s.audit.calls) == 1


@pytest.mark.asyncio
async def test_an_integration_under_a_public_host_is_served_as_the_public_host_on_the_fast_lane_without_release():
    s = LaneSetup()
    s.kind.integrations = (UNDER_PUBLIC_HOST,)
    result, _ = await s.decider.decide(_i("api/v4/projects", at="registry.example/private/team"))
    assert isinstance(result, Allow) and result.authorization is None
    assert s.kind.lanes == [LaneName.FAST]
    assert "release" not in s.rec.events


@pytest.mark.asyncio
async def test_a_public_host_outside_the_callers_groups_is_denied_on_the_fast_lane_with_a_strict_row():
    s = LaneSetup()
    s.kind.public_host_groups = ()
    result, _ = await s.decider.decide(_registry())
    assert _reason(result) is DenyReason.PUBLIC_HOST_NOT_ALLOWED
    assert s.kind.lanes == [LaneName.FAST]
    [(records, strict, _)] = s.fast_audit.calls
    assert strict is True
    assert [(r.decision, r.reason) for r in records] == [("deny", "public_host_not_allowed")]
    assert s.audit.calls == []


@pytest.mark.asyncio
async def test_the_lane_follows_the_union_of_every_group_whatever_the_callers_groups():
    """The lane is picked before the caller is read: a host of a group the caller lacks still takes the fast lane."""
    s = LaneSetup()
    s.kind.public_host_groups = ("npm",)
    await s.decider.decide(_i("x", at="other.example:8443"))
    assert s.kind.lanes == [LaneName.FAST]


@pytest.mark.asyncio
async def test_a_fast_lane_selection_not_owned_by_a_public_host_is_no_integration_before_gate_and_release():
    s = LaneSetup()
    real = s.decider._select

    def owned_by_an_integration(request, validated, ctx, trace):
        return dataclasses.replace(real(request, validated, ctx, trace), integration=DEFAULT)

    s.decider._select = owned_by_an_integration
    result, _ = await s.decider.decide(_registry(method="PUT"))
    assert _reason(result) is DenyReason.NO_INTEGRATION
    assert "find_or_create" not in s.rec.events
    assert "release" not in s.rec.events


# --- AC7/AC8: an npm registry public host group ---------------------------------------------------------------------

_PACKAGED_TARBALL = "left-pad/-/left-pad-1.3.0.tgz"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "HEAD"])
@pytest.mark.parametrize("rest", [_PACKAGED_TARBALL, "@types%2Fnode"], ids=["tarball", "scoped-name"])
async def test_an_npm_public_host_allows_with_no_credential_on_the_fast_lane(method, rest):
    s = LaneSetup(public_hosts=NPM_GROUPS)
    request = _i(rest, at="registry.npmjs.org", method=method)
    result, _ = await s.decider.decide(request)
    upstream = Upstream("registry.npmjs.org", 443, True, f"/{rest}")
    assert result == Allow(None, upstream)
    assert result.kind is DecisionKind.ALLOW
    answer = render(result, request.raw_path)
    assert answer.upstream == upstream
    assert answer.headers == (("Cache-Control", "no-store"),)
    assert s.kind.lanes == [LaneName.FAST]
    assert len(s.fast_audit.calls) == 1
    assert s.audit.calls == []
    assert s.releaser.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_factory",
    [
        lambda: _request(raw_path=f"/{_PACKAGED_TARBALL}", raw_query=None),
        lambda: _i(_PACKAGED_TARBALL, at="unknown.example"),
    ],
    ids=["outside-the-route", "unknown-host"],
)
async def test_a_tarball_address_off_the_public_host_is_denied_with_no_upstream(request_factory):
    s = LaneSetup(public_hosts=NPM_GROUPS)
    request = request_factory()
    result, _ = await s.decider.decide(request)
    assert isinstance(result, Deny)
    assert render(result, request.raw_path).upstream is None
    assert s.kind.lanes in ([], [LaneName.INTEGRATION])
    assert s.releaser.calls == []


# --- Strictness and the write path are the lane's ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_fast_lane_deny_is_written_strictly_to_the_fast_audit():
    s = LaneSetup()
    await s.decider.decide(_registry(method="PUT"))
    [(records, strict, _)] = s.fast_audit.calls
    assert strict is True
    assert [r.decision for r in records] == ["deny"]


@pytest.mark.asyncio
async def test_a_failed_fast_lane_deny_write_is_unavailable():
    s = LaneSetup()
    s.fast_audit.error = OSError("db down")
    result, _ = await s.decider.decide(_registry(method="PUT"))
    assert _reason(result) is DenyReason.UNAVAILABLE


# --- AC2: each lane answers while the other is full ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_full_integration_lane_still_answers_the_fast_lane():
    s = LaneSetup(max_in_flight=1)
    await s.decider._slots.acquire()
    fast, _ = await s.decider.decide(_registry())
    integration, _ = await s.decider.decide(_request())
    assert isinstance(fast, Allow)
    assert _reason(integration) is DenyReason.UNAVAILABLE


@pytest.mark.asyncio
async def test_a_full_fast_lane_still_answers_the_integration_lane():
    s = LaneSetup(fast_slots=1)
    await s.fast_slots.acquire()
    integration, _ = await s.decider.decide(_request())
    fast, _ = await s.decider.decide(_registry())
    assert isinstance(integration, Allow) and integration.authorization is not None
    assert _reason(fast) is DenyReason.UNAVAILABLE


# --- AC3: a full fast lane waits, then gets the freed slot or 503 ------------------------------------------------


@pytest.mark.asyncio
async def test_a_full_fast_lane_waits_and_gets_a_slot_that_frees_up():
    s = LaneSetup(fast_slots=1, wait_seconds=1.0)
    await s.fast_slots.acquire()
    asyncio.get_running_loop().call_later(0.05, s.fast_slots.release)
    result, _ = await s.decider.decide(_registry())
    assert isinstance(result, Allow)


@pytest.mark.asyncio
async def test_a_full_fast_lane_answers_unavailable_after_the_wait():
    s = LaneSetup(fast_slots=1, wait_seconds=0.05)
    await s.fast_slots.acquire()
    started = time.monotonic()
    result, _ = await s.decider.decide(_registry())
    elapsed = time.monotonic() - started
    assert _reason(result) is DenyReason.UNAVAILABLE
    assert 0.04 <= elapsed < 1.0
    assert s.verifier.calls == 0
    assert s.fast_audit.calls == []


@pytest.mark.asyncio
async def test_the_full_integration_lane_still_refuses_at_once():
    s = LaneSetup(max_in_flight=1, wait_seconds=5.0)
    await s.decider._slots.acquire()
    started = time.monotonic()
    result, _ = await s.decider.decide(_request())
    assert _reason(result) is DenyReason.UNAVAILABLE
    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_the_wait_counts_against_the_decision_budget(monkeypatch):
    monkeypatch.setattr(decide_module, "DECIDE_BUDGET_SECONDS", 0.3)
    gate_event = asyncio.Event()
    s = LaneSetup(fast_slots=1, wait_seconds=0.25, gate_event=gate_event)
    await s.fast_slots.acquire()
    asyncio.get_running_loop().call_later(0.2, s.fast_slots.release)
    started = time.monotonic()
    result, _ = await s.decider.decide(_registry())
    elapsed = time.monotonic() - started
    assert _reason(result) is DenyReason.UNAVAILABLE
    assert elapsed < 0.45  # the steps got what was left of the budget, not a fresh one
    gate_event.set()
    await s.decider.aclose()


# --- Fast-lane notes ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fast_notes_carry_the_lane_and_take_no_integration_note_slot(monkeypatch):
    monkeypatch.setattr(decide_module, "NOTE_MAX_IN_FLIGHT", 0)
    s = LaneSetup()
    hook = FakeHook(s.rec, gate_event=asyncio.Event())
    s.kind.hook = hook
    await s.decider.decide(_registry())
    await _settle()
    assert [note.lane for note in hook.notes] == ["fast"]
    assert s.decider._notes_in_flight == 0
    await s.decider.decide(_request())  # the integration bound is full (0): its note is dropped
    await _settle()
    assert [note.lane for note in hook.notes] == ["fast"]
    hook.gate_event.set()
    await s.decider.aclose()


@pytest.mark.asyncio
async def test_fast_notes_have_their_own_bound(monkeypatch):
    monkeypatch.setattr(decide_module, "FAST_NOTE_MAX_IN_FLIGHT", 0)
    s = LaneSetup()
    hook = FakeHook(s.rec)
    s.kind.hook = hook
    await s.decider.decide(_registry())
    await s.decider.decide(_request())
    await s.decider.aclose()
    assert [note.lane for note in hook.notes] == ["integration"]


def test_fast_note_bound_constant():
    assert decide_module.FAST_NOTE_MAX_IN_FLIGHT == 64


def test_a_note_is_on_the_integration_lane_by_default():
    assert DecisionNote("allow", None, "i", "GET", None, None, None).lane == "integration"


def _note(lane: str) -> DecisionNote:
    return DecisionNote("allow", None, "i", "GET", "https://registry.example/npm/a", None, "req-1", lane=lane)


@pytest.mark.asyncio
async def test_the_session_hook_appends_no_event_for_a_fast_note(monkeypatch):
    calls: list[tuple] = []

    async def append(session_id, kind, payload, **kwargs):
        calls.append((session_id, kind))

    monkeypatch.setattr(ga, "append_backend_event", append)
    hook = ga.SessionDecisionHook("s1", "work")
    await hook.decided(_note("fast"))
    assert calls == []
    await hook.decided(_note("integration"))
    assert calls == [("s1", "gateway.decision")]


# --- Shutdown: the fast sink's queue is flushed within the drain bound --------------------------------------------


class ClosingAudit(FakeAudit):
    def __init__(self, hang: bool = False) -> None:
        super().__init__()
        self.hang = hang
        self.closed = False
        self.cancelled = False

    async def aclose(self) -> None:
        try:
            if self.hang:
                await asyncio.Event().wait()
            self.closed = True
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.mark.asyncio
async def test_aclose_closes_the_fast_sink():
    s = LaneSetup(fast_audit=ClosingAudit())

    async with asyncio.timeout(2.0):
        await s.decider.aclose()

    assert s.fast_audit.closed


@pytest.mark.asyncio
async def test_a_hung_fast_sink_close_is_cut_at_the_drain_bound(monkeypatch):
    monkeypatch.setattr(decide_module, "ACLOSE_DRAIN_SECONDS", 0.1)
    s = LaneSetup(fast_audit=ClosingAudit(hang=True))
    started = time.monotonic()

    async with asyncio.timeout(2.0):
        await s.decider.aclose()

    assert time.monotonic() - started < 0.5
    assert s.fast_audit.cancelled and not s.fast_audit.closed


@pytest.mark.asyncio
async def test_aclose_works_with_a_fast_sink_that_has_no_aclose():
    s = LaneSetup()
    async with asyncio.timeout(2.0):
        await s.decider.aclose()
