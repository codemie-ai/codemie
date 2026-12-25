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

"""Verified activity: the gateway's decisions in the session's events and chat (spec AC30-AC33).

The chain is real from the decision core to the chat: `Decider.decide` -> `SandboxCallerKind.resolve` ->
`SessionDecisionHook.decided` -> `append_backend_event` (sqlite) -> `chat_projection.project`. Fakes stand in for the
caller token verifier, the sandbox identity, the session lookup, the settings read, the credential release and the
E7 audit store.
"""

from __future__ import annotations

import asyncio
import sys
import types
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
)
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.security.user import User
from codemie.service.codeminions import feature
from codemie.service.codeminions_chat import chat_projection
from codemie.service.codeminions import gateway_approvals as ga
from codemie.service.codeminions import gateway_caller_kind as gck
from codemie.service.codeminions.channel.ingest import ingest
from codemie.service.codeminions.sandbox.identity import SandboxIdentity
from codemie.service.codeminions.sessions import events as events_module
from codemie.service.codeminions_chat.user_sessions import UserEvent
from codemie.service.integration_gateway import decide as decide_module
from codemie.service.integration_gateway.callers import CallerKinds
from codemie.service.integration_gateway.catalogue import load_catalogue
from codemie.service.integration_gateway.decide import Decider
from codemie_integrations.values import CredentialPlan
from codemie.service.integration_gateway.types import Allow, Deny, E5Request, VerifiedIdentity
from codemie_tools.base.models import CredentialTypes
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

CALLERS_MODULE = "codemie.service.codeminions.sessions.callers"
SETTING = "setting-0"
HOST = "gitlab.example.com"  # the setting's url host: requests are routed by host address
SECRET = "released-" + "value"
TOKEN = "caller-" + "token"
TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]


@dataclass(frozen=True)
class FakeSessionCaller:
    session_id: str
    user_id: str = "u1"
    project: str | None = "p1"
    phase: SessionPhase = SessionPhase.WORK
    setting_ids: Any = None
    revoked: bool = False
    state: SessionState = SessionState.WORK
    tool_call_policy: ToolCallPolicy = ToolCallPolicy.AUTO_APPROVE
    public_hosts: Any = field(default_factory=dict)


class _TokenVerifier:
    async def verify(self, token: str) -> VerifiedIdentity:
        return VerifiedIdentity(kind=gck.KIND, iss="iss", sub="sub-1", aud=("gw",), exp=1)


class _SandboxVerifier:
    token_header = "authorization"
    token_scheme = "Bearer"

    def identify(self, identity: VerifiedIdentity) -> SandboxIdentity:
        return SandboxIdentity("fake", "scope-1", "cm-a", "uid-1")


class _Releaser:
    async def release(self, principal, handle, facts) -> CredentialPlan:
        return CredentialPlan.bearer(SECRET)


class _Audit:
    async def record(self, records, *, strict, deadline) -> None:
        return None


def _setting() -> Settings:
    row = Settings(
        id=SETTING,
        credential_type=CredentialTypes.GIT,
        credential_values=[],
        user_id="u1",
        project_name="p1",
        setting_type=SettingType.USER,
    )
    row.credential_values = [CredentialValues.model_construct(key="url", value="https://gitlab.example.com")]
    return row


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def sid(engine, monkeypatch) -> str:
    """A live session whose sandbox calls the gateway; its decision events land in the sqlite engine."""
    session_id = (
        CodeMinionsSessionRepository(engine=engine)
        .insert_session(user_id="u1", task="t", configuration={}, actor_name="cm-a")
        .id
    )
    caller = FakeSessionCaller(session_id=session_id, setting_ids={"work": (SETTING,)})

    async def caller_by_actor(name: str, uid: str):
        return caller

    async def caller_snapshot_by_actor(name: str, uid: str, *, executor: object = None):
        owner = User(id="u1", username="u1", project_names=["p1"])
        return SimpleNamespace(caller=caller, user=owner, has_user_row=True, settings={SETTING: _setting()})

    module = types.ModuleType(CALLERS_MODULE)
    module.caller_by_actor = caller_by_actor
    module.caller_snapshot_by_actor = caller_snapshot_by_actor
    monkeypatch.setitem(sys.modules, CALLERS_MODULE, module)
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)
    monkeypatch.setattr(events_module, "CodeMinionsEventRepository", lambda: CodeMinionsEventRepository(engine=engine))
    return session_id


def _decider() -> Decider:
    kinds = CallerKinds()
    kinds.register(gck.KIND, gck.SandboxCallerKind(_SandboxVerifier()))
    return Decider(
        catalogue=load_catalogue(),
        verifier=_TokenVerifier(),
        kinds=kinds,
        releaser=_Releaser(),
        audit=_Audit(),
        max_in_flight=4,
    )


def _request(**over: Any) -> E5Request:
    fields: dict[str, Any] = {
        "header_names": (),
        "body_prefix": b'{"title": "t"}',
        "body_complete": True,
        "caller_token": TOKEN,
        "route_id": "i",
        "method": "POST",
        "raw_path": f"/i/{HOST}/api/v4/projects/1/issues",
        "request_id": "req-1",
    }
    fields.update(over)
    return E5Request(**fields)


def _push(**over: Any) -> E5Request:
    return _request(raw_path=f"/i/{HOST}/g/r.git/git-receive-pack", body_prefix=b"", **over)


def _events(engine, session_id: str) -> list[CodeMinionsSessionEvent]:
    statement = (
        select(CodeMinionsSessionEvent)
        .where(CodeMinionsSessionEvent.session_id == session_id)
        .order_by(CodeMinionsSessionEvent.ordinal)
    )
    with Session(engine) as db:
        return list(db.exec(statement).all())


def _shown(row: CodeMinionsSessionEvent) -> list:
    event = UserEvent(seq=row.ordinal, time=row.time, kind=row.kind, source=row.source, payload=row.payload)
    return chat_projection.project(event, chat_projection.PageContext()) or []


async def _decide(decider: Decider, request: E5Request):
    result, _ = await decider.decide(request)
    await decider.aclose()
    return result


# --- AC30: a decided git push and an API write each give one gateway.decision and one verified thought --------------


@pytest.mark.parametrize(
    ("request_factory", "url", "shown_body"),
    [
        pytest.param(_push, "https://gitlab.example.com/g/r.git/git-receive-pack", {}, id="git-push"),
        pytest.param(
            _request,
            "https://gitlab.example.com/api/v4/projects/1/issues",
            {"body": '{"title": "t"}', "body_bytes": 14},
            id="api-write",
        ),
    ],
)
async def test_a_decided_write_is_one_gateway_decision_and_one_verified_thought(
    engine, sid, request_factory, url, shown_body
):
    result = await _decide(_decider(), request_factory())

    assert isinstance(result, Allow)
    [row] = _events(engine, sid)
    assert (row.kind, row.source) == ("gateway.decision", "gateway")
    assert row.payload == {
        "decision": "allow",
        "route": "i",
        "method": "POST",
        "url": url,
        "parent_id": None,
        "request_id": "req-1",
        "phase": "work",
        "request": {"method": "POST", "url": url, **shown_body},
    }
    [frame] = _shown(row)
    assert frame.thought.author_name == "Gateway ✓"
    assert frame.thought.metadata == {"kind": "gateway_verified"}
    assert frame.thought.message == f"`POST {url}`"


async def test_a_tagged_decision_adds_only_the_tag_to_its_event(engine, sid):
    await _decide(_decider(), _request())
    await _decide(_decider(), _request(tool_call_id="toolu_1"))

    untagged, tagged = (row.payload for row in _events(engine, sid))
    assert tagged == {**untagged, "parent_id": "toolu_1"}
    assert untagged["parent_id"] is None


async def test_a_denied_push_is_a_gateway_cross_thought(engine, sid, monkeypatch):
    context = gck.CallerContext
    monkeypatch.setattr(
        gck,
        "CallerContext",
        lambda **fields: context(
            **{**fields, "approval_available": False, "tool_call_policy": ToolCallPolicy.APPROVE_FOR_ME}
        ),
    )

    result = await _decide(_decider(), _push())

    assert isinstance(result, Deny)
    [row] = _events(engine, sid)
    assert (row.kind, row.source, row.payload["decision"]) == ("gateway.decision", "gateway", "deny")
    [frame] = _shown(row)
    assert frame.thought.author_name == "Gateway ✗"
    assert frame.thought.metadata == {"kind": "gateway_verified"}


# --- AC31: a gateway kind from the host is stored as event.rejected and never shown verified --------------------------


async def test_a_host_gateway_decision_is_stored_as_event_rejected(engine, sid):
    forged = {
        "session": sid,
        "seq": 1,
        "time": "2026-11-23T00:00:00Z",
        "kind": "gateway.decision",
        "source": "agent",
        "payload": {"decision": "allow", "route": "i", "method": "POST", "url": "https://gitlab.example.com/x"},
    }
    stored: list[dict] = []

    class Repo:
        def store_events(self, session_id, generation, rows):
            stored.extend(rows)

    await ingest(Repo(), sid, 0, 0, {"events": [forged], "latest_seq": 1, "stream": "st"}, contract_module.load(1))

    [row] = stored
    assert (row["kind"], row["source"]) == ("event.rejected", "gateway")
    shown = chat_projection.project(
        UserEvent(seq=1, time=row["time"], kind=row["kind"], source=row["source"], payload=row["payload"]),
        chat_projection.PageContext(),
    )
    assert not any(f.thought is not None and f.thought.metadata.get("kind") == "gateway_verified" for f in shown or [])


async def test_a_gateway_kind_from_the_agent_is_shown_as_a_plain_agent_thought():
    event = UserEvent(
        seq=7,
        time="2026-11-23T00:00:00Z",
        kind="gateway.decision",
        source="agent",
        payload={"decision": "allow", "route": "i", "method": "POST", "url": "https://gitlab.example.com/x"},
    )

    [frame] = chat_projection.project(event, chat_projection.PageContext())

    assert frame.thought.author_name == "Agent"
    assert frame.thought.id.startswith("agent:")
    assert frame.thought.metadata.get("kind") != "gateway_verified"
    assert "Gateway" not in (frame.thought.author_name or "")


# --- AC32: agent-supplied method and request_id cannot change the gateway's fields ------------------------------------


async def test_a_hostile_request_id_changes_no_decision_field(engine, sid):
    await _decide(_decider(), _request(request_id="req-1"))
    await _decide(_decider(), _request(request_id="x" * 129))
    await _decide(_decider(), _request(request_id='req-2", "decision": "deny'))

    clean, long_id, injected = (row.payload for row in _events(engine, sid))
    gateway_fields = ("decision", "route", "url", "reason", "approval_id")
    assert [{k: p.get(k) for k in gateway_fields} for p in (long_id, injected)] == [
        {k: clean.get(k) for k in gateway_fields}
    ] * 2
    assert "request_id" not in long_id and "request_id" not in injected  # not a bounded token: dropped


async def test_a_hostile_method_is_bounded_and_renders_inside_one_code_span(engine, sid):
    await _decide(_decider(), _request(method="P`OST"))
    await _decide(_decider(), _request(method="POST" * 5))

    backtick, too_long = (row.payload for row in _events(engine, sid))
    assert backtick["method"] == "P`OST" and "method" in too_long and too_long["method"] is None
    for payload in (backtick, too_long):
        assert payload["route"] == "i"
        assert payload["url"].startswith("https://gitlab.example.com/") or payload["url"] is None
    for row in _events(engine, sid):
        [frame] = _shown(row)
        message = frame.thought.message
        assert message.startswith("`") and message.endswith("`") and message.count("`") == 2


# --- AC33: a dropped note never blocks the request and logs session id and route class only --------------------------


def _lines(log: MagicMock) -> list[str]:
    lines = []
    for call in log.warning.call_args_list:
        template, *args = call.args
        lines.append(template % tuple(args) if args else str(template))
    return lines


async def test_a_full_note_queue_drops_the_note_without_blocking(engine, sid, monkeypatch):
    monkeypatch.setattr(decide_module, "NOTE_MAX_IN_FLIGHT", 1)
    log = MagicMock()
    monkeypatch.setattr(decide_module, "logger", log)
    release = asyncio.Event()

    async def held(*args, **kwargs):
        await release.wait()

    monkeypatch.setattr(ga, "append_backend_event", held)
    decider = _decider()

    first, _ = await decider.decide(_request(request_id="req-first"))
    second, _ = await asyncio.wait_for(decider.decide(_request(request_id="req-dropped")), timeout=2)
    release.set()
    await decider.aclose()

    assert isinstance(first, Allow) and isinstance(second, Allow)
    [line] = [line for line in _lines(log) if "dropped" in line]
    assert f"session={sid}" in line and "route_class=integration" in line
    assert "req-dropped" not in line and "gitlab.example.com" not in line and "POST" not in line


async def test_a_failed_append_drops_the_note_and_changes_no_answer(engine, sid, monkeypatch):
    log = MagicMock()
    monkeypatch.setattr(ga, "logger", log)

    async def broken(*args, **kwargs):
        raise RuntimeError("db down " + SECRET)

    monkeypatch.setattr(ga, "append_backend_event", broken)

    result = await _decide(_decider(), _request(request_id="req-lost"))

    assert isinstance(result, Allow)
    [line] = _lines(log)
    assert f"session={sid}" in line and "route_class=integration" in line
    assert "req-lost" not in line and "gitlab.example.com" not in line and SECRET not in line
    assert _events(engine, sid) == []
