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

"""An in-memory CodeMinions host behind the ``Transport`` protocol, so the real ``ChannelClient`` runs against it.

``FakeRouter`` is the transport: it routes each request by the address authority to the ``FakeHost`` of that actor
(``router.add(actor_name)``) and answers with real HTTP status codes and contract bodies, so the client's answer
pipeline (schema check, typed errors, Host-moved rule) runs unchanged. ``router.address_of`` maps a binding (anything
with ``actor_name``) to its ``ChannelAddress``; ``router.client()`` builds a ``ChannelClient`` over the router.

A ``FakeHost`` models one host process:

- **claim**: ``token`` is the claimed channel token (None: unclaimed). A ``hello`` claims an unclaimed host; a
  ``hello`` with another token is ``401`` unless its ``reclaim.current`` equals the claimed token, which then claims
  ``reclaim.new``. Every other call with a wrong token is ``401`` (which the client reports as ``HostMoved``).
  ``host.claim(token)`` claims directly, for tests that start from a claimed channel.
- **fence**: ``fenced`` answers every message ``409 fenced``; a ``200 hello`` lifts it and raises ``epoch``. With
  ``fence_on_checkpoint`` (default on), accepting ``session.checkpoint`` or ``session.stop`` emits a
  ``checkpoint.done`` event and fences, as the real host does.
- **stream and seq**: ``stream`` is the host's stream id; a message or ack naming another one is
  ``409 stream_mismatch``. ``emit(kind, payload)`` appends an E3 event at the next seq; ``events`` serves seq >
  ``after``; ``hello`` answers ``seq_ahead``/``seq_gap`` as the contract says. ``restart(...)`` models Host moved: a new
  stream (and optionally fewer retained events), no fence.
- **messages**: accepted messages land in ``received`` (deduplicated by message id, as the host does);
  ``received_kinds()`` lists their kinds in order.
- **lifecycle**: ``session_id`` is bound by the first ``hello`` (None until then); a ``hello`` naming another id is
  ``401``. ``phase`` is None, ``setup_done`` (after ``session.start``) or ``stopped``. A
  second ``session.start`` is refused ``already_started``; after ``session.stop`` every message but
  ``sandbox.probe.run`` is refused ``session.unavailable`` (both as ``message.refused`` events after the 202). Nothing
  is refused before ``session.start``: the runtime never said so.
- **turn**: ``turn_active`` models the agent's running turn (tests set it True). A ``session.interrupt`` is recorded in
  ``interrupts`` (its message id) and cancels the turn (a running one ends with ``agent.turn_end {stopReason: cancelled}``; the agent session stays), so the next checkpoint is answered rather than refused ``busy``.
- **agent start**: ``script_agent_start(*outcomes)`` queues what each ``session.agent`` does (none queued: nothing, as
  before). ``ready`` emits ``agent.start {state: ready, mode: new, input_message_id}``. ``failed`` emits ``agent.start {state: failed,
  mode: new, input_message_id}``, ``session.phase setup_done`` and ``agent.turn_end {stopReason: error, input_message_id}`` (the host has
  no agent session after it). ``failed_recorded`` is ``failed`` after the agent session was recorded
  (``agent_recorded``), so the next ``session.agent`` is refused ``already_started``; a ``session.reset`` forgets the
  agent session; with ``answers_reset`` it also emits ``session.reset.done``.
- **snapshot outstanding**: while ``snapshot_outstanding`` is set (a requested workspace snapshot is running) a
  ``session.reset`` is refused with the retryable ``busy`` and ``error.cause: snapshot`` and changes nothing, but the
  id is remembered, so a repeat of it is answered 202 and not processed (as the real host does);
  ``finish_snapshot()`` releases it and emits the snapshot's own ``workspace.snapshot`` event.
- **scripted answers**: ``script(call, status, body)`` queues an answer for the next request of ``call``
  (``hello``, ``messages``, ``events``, ``ack``, ``health``) ahead of the model; ``script_error(call, exc)`` queues an
  exception raised by the transport (e.g. ``HostUnavailable``). Use ``failure(code, **fields)`` for a contract failure
  body. A scripted answer changes no host state.
- **lease threshold**: ``lease_epoch`` is the highest owner lease epoch the host has accepted (0: none yet). A ``hello``
  or message carrying a lower ``lease_epoch`` is ``409 stale_lease`` before anything else of it is looked at (after the
  token); an accepted one (hello 200, message 202) raises it.
- **records**: every request is appended to ``calls`` as a ``HostCall`` (call name, body or query, status answered).

Events wait: an ``events`` request with nothing new waits up to ``min(wait, long_poll_s)`` seconds for an ``emit``
(``long_poll_s`` defaults to 0, so tests never sleep unless they ask to).
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import httpx

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.service.codeminions.channel.client import CHANNEL_HEADER, ChannelClient, ChannelTiming
from codemie.service.codeminions.channel.outbox import CONTROL_KINDS, STOP_KIND
from codemie.service.codeminions.sandbox.values import ChannelAddress

ROUTER_URL = "https://router.test"
TIMING = ChannelTiming(wait_margin_s=1, request_timeout_s=5, pool_timeout_s=1, pool_size=1)

_CALLS = {
    ("POST", "/v1/hello"): "hello",
    ("POST", "/v1/messages"): "messages",
    ("GET", "/v1/events"): "events",
    ("POST", "/v1/ack"): "ack",
    ("GET", "/v1/health"): "health",
}


_AGENT_START = {"agent": "claude", "model": None}  # the fields the contract requires beside state and mode


def failure(code: str, **fields: Any) -> dict[str, Any]:
    """A contract failure body, e.g. ``failure("invalid_request", detail="x")`` or ``failure("fenced")``."""
    return {"code": code, **fields}


def _default_payload(kind: str) -> dict[str, Any]:
    """The payload an ``emit`` without one carries: the smallest the contract accepts for ``kind``."""
    return {"result": "ok"} if kind == "setup.done" else {}


def new_stream() -> str:
    return f"stream-{secrets.token_hex(4)}"


@dataclass
class HostCall:
    """One request the host received: the call name, its JSON body or query, and the status it answered."""

    call: str
    body: Any
    status: int | None = None


@dataclass
class _Scripted:
    status: int = 0
    body: Any = None
    error: BaseException | None = None


@dataclass
class FakeHost:
    session_id: str | None = None
    stream: str = field(default_factory=new_stream)
    token: str | None = None
    epoch: int = 0
    lease_epoch: int = 0
    parts: list[str] | None = None  # the hello answer's capability names; None leaves the key out (a text-only host)
    options: list[str] | None = None  # a hello of the older contract names these; the client ignores them
    capabilities: list[str] | None = None  # ditto
    hello_reset_epoch: int | None = None  # the hello answer's ``reset_epoch``; None leaves the key out (an old host)
    fenced: bool = False
    fence_on_checkpoint: bool = True
    phase: str | None = None
    turn_active: bool = False
    interrupts: list[str] = field(default_factory=list)
    agent_recorded: bool = False
    answers_reset: bool = False  # a ``session.reset`` is answered with ``session.reset.done`` (and forgets the agent)
    snapshot_outstanding: bool = False  # a requested snapshot is running: ``session.reset`` is refused busy (snapshot)
    agent_starts: deque[str] = field(default_factory=deque)
    oldest_seq: int = 1
    acked_seq: int = 0
    long_poll_s: float = 0.0
    version: int = field(default_factory=contract_module.current)
    events: list[dict[str, Any]] = field(default_factory=list)
    received: list[dict[str, Any]] = field(default_factory=list)
    calls: list[HostCall] = field(default_factory=list)
    _scripted: dict[str, deque[_Scripted]] = field(default_factory=dict)
    _emitted: asyncio.Event | None = None
    _seen: set[str] = field(default_factory=set)

    # --- test controls ----------------------------------------------------------------------------------------------

    def claim(self, token: str) -> None:
        self.token = token

    def script(self, call: str, status: int, body: Any = None) -> None:
        self._scripted.setdefault(call, deque()).append(_Scripted(status=status, body=body))

    def script_agent_start(self, *outcomes: str) -> None:
        """What the next ``session.agent`` messages do: ``ready``, ``failed`` or ``failed_recorded``."""
        self.agent_starts.extend(outcomes)

    def finish_snapshot(self, request_id: str = "s-1") -> None:
        """The outstanding snapshot ends: a ``session.reset`` is accepted again; its own event is emitted."""
        self.snapshot_outstanding = False
        self.emit("workspace.snapshot", {"request_id": request_id})

    def script_error(self, call: str, error: BaseException) -> None:
        self._scripted.setdefault(call, deque()).append(_Scripted(error=error))

    def emit(self, kind: str, payload: dict[str, Any] | None = None) -> int:
        seq = self.latest_seq + 1
        self.events.append(
            {
                "session": self.session_id,
                "seq": seq,
                "time": "2026-11-18T10:00:00Z",
                "kind": kind,
                "source": "agent",
                "payload": _default_payload(kind) if payload is None else payload,
            }
        )
        if self._emitted is not None:
            self._emitted.set()
        return seq

    def restart(self, stream: str | None = None, keep_through: int = 0) -> None:
        """Host moved: a new process with a new stream, events kept up to ``keep_through``, no fence."""
        self.stream = stream or new_stream()
        self.events = [e for e in self.events if e["seq"] <= keep_through]
        self.fenced = False
        self.acked_seq = min(self.acked_seq, keep_through)
        self._seen = set()

    @property
    def latest_seq(self) -> int:
        return self.events[-1]["seq"] if self.events else 0

    def received_kinds(self) -> list[str]:
        return [m["kind"] for m in self.received]

    def calls_of(self, call: str) -> list[HostCall]:
        return [c for c in self.calls if c.call == call]

    # --- request handling -------------------------------------------------------------------------------------------

    async def handle(self, call: str, headers: dict[str, str], body: Any, params: Any) -> tuple[int, Any]:
        record = HostCall(call, body if body is not None else params)
        self.calls.append(record)
        scripted = self._scripted.get(call)
        if scripted:
            answer = scripted.popleft()
            if answer.error is not None:
                raise answer.error
            record.status = answer.status
            return answer.status, answer.body
        status, answer_body = await getattr(self, f"_{call}")(headers.get(CHANNEL_HEADER), body, params)
        record.status = status
        return status, answer_body

    async def _hello(self, token: str | None, body: dict, _params: Any) -> tuple[int, Any]:
        if self.session_id is None:
            self.session_id = body["session_id"]
        if body["session_id"] != self.session_id:
            return 401, None
        if not self._accept_claim(token, body.get("reclaim")):
            return 401, None
        if body["lease_epoch"] < self.lease_epoch:
            return 409, failure("stale_lease", lease_epoch=self.lease_epoch)
        if body["after_seq"] > self.latest_seq:
            return 409, failure("seq_ahead", latest_seq=self.latest_seq, stream=self.stream, epoch=self.epoch)
        if body["after_seq"] < self.oldest_seq - 1:
            return 409, failure("seq_gap", oldest_seq=self.oldest_seq, latest_seq=self.latest_seq)
        self.epoch += 1
        self.fenced = False
        self.lease_epoch = max(self.lease_epoch, body["lease_epoch"])
        return 200, {
            "version": self.version,
            "accepts": [],
            "epoch": self.epoch,
            "latest_seq": self.latest_seq,
            "oldest_seq": self.oldest_seq,
            "stream": self.stream,
            "acp": None,
            "event_max_bytes": 1048576,
            **({"reset_epoch": self.hello_reset_epoch} if self.hello_reset_epoch is not None else {}),
            **({"parts": self.parts} if self.parts is not None else {}),
            **({"options": self.options} if self.options is not None else {}),
            **({"capabilities": self.capabilities} if self.capabilities is not None else {}),
        }

    def _accept_claim(self, token: str | None, reclaim: dict[str, str] | None) -> bool:
        if self.token is None or token == self.token:
            self.token = token
            return True
        if reclaim is not None and reclaim["current"] == self.token and reclaim["new"] == token:
            self.token = token
            return True
        return False

    async def _messages(self, token: str | None, body: dict, _params: Any) -> tuple[int, Any]:
        if token is None or token != self.token:
            return 401, None
        if body["lease_epoch"] < self.lease_epoch:
            return 409, failure("stale_lease", lease_epoch=self.lease_epoch)
        if body["stream"] != self.stream:
            return 409, failure("stream_mismatch", stream=self.stream, latest_seq=self.latest_seq)
        if self.fenced:
            return 409, failure("fenced")
        self.lease_epoch = max(self.lease_epoch, body["lease_epoch"])
        if body["message_id"] not in self._seen:
            self._seen.add(body["message_id"])
            self.received.append(body)
            self._apply(body)
            if self.fence_on_checkpoint and body["kind"] in CONTROL_KINDS:
                self.emit("checkpoint.done", {"repositories": []})
                self.fenced = True
        return 202, {"received": body["message_id"]}

    def _apply(self, message: dict) -> None:
        kind = message["kind"]
        if self.phase == "stopped":
            if kind != "sandbox.probe.run":
                self._refuse(message, "session.unavailable", "the session is stopped")
            return
        if kind == "session.start":
            if self.phase is not None:
                self._refuse(message, "already_started", "session.start was already accepted")
            else:
                self.phase = "setup_done"
        elif kind == STOP_KIND:
            self.phase = "stopped"
        elif kind == "session.reset":
            if self.snapshot_outstanding:
                self._refuse(message, "busy", "a workspace snapshot is outstanding", retryable=True, cause="snapshot")
                # the id stays in ``_seen``, as in the real host: a repeat of it is answered 202 and never processed
                return
            self.agent_recorded = False
            if self.answers_reset:
                self.emit(
                    "session.reset.done",
                    {
                        "reset_id": message["message_id"],
                        "reset_epoch": (message.get("payload") or {}).get("reset_epoch"),
                    },
                )
        elif kind == "session.agent":
            self._start_agent(message)
        elif kind == "session.interrupt":
            self.interrupts.append(message["message_id"])
            if self.turn_active:
                self.turn_active = False
                self.emit("agent.turn_end", {"stopReason": "cancelled"})

    def _start_agent(self, message: dict) -> None:
        if self.agent_recorded:
            self._refuse(message, "already_started", "the agent session is already started")
            return
        if not self.agent_starts:
            return
        outcome = self.agent_starts.popleft()
        input_id = message["message_id"]  # the command that started the agent, named in the answer
        if outcome == "ready":
            self.agent_recorded = True
            self.emit("agent.start", {**_AGENT_START, "state": "ready", "mode": "new", "input_message_id": input_id})
            return
        self.agent_recorded = outcome == "failed_recorded"
        self.emit(
            "agent.start",
            {
                **_AGENT_START,
                "state": "failed",
                "mode": "new",
                "error": "the agent could not start",
                "input_message_id": input_id,
            },
        )
        self.emit("session.phase", {"phase": "setup_done"})
        self.emit("agent.turn_end", {"stopReason": "error", "input_message_id": input_id})

    def _refuse(
        self, message: dict, code: str, text: str, *, retryable: bool = False, cause: str | None = None
    ) -> None:
        error = {"code": code, "message": text, "retryable": retryable, **({"cause": cause} if cause else {})}
        self.emit("message.refused", {"message_id": message["message_id"], "error": error})

    async def _events(self, token: str | None, _body: Any, params: dict) -> tuple[int, Any]:
        if token is None or token != self.token:
            return 401, None
        after = params["after"]
        if after >= self.latest_seq and self.long_poll_s > 0:
            await self._wait_for_emit(min(params["wait"], self.long_poll_s))
        events = [e for e in self.events if e["seq"] > after][: params["max"]]
        return 200, {"events": events, "latest_seq": self.latest_seq, "stream": self.stream}

    async def _wait_for_emit(self, timeout: float) -> None:
        self._emitted = asyncio.Event()
        try:
            await asyncio.wait_for(self._emitted.wait(), timeout)
        except TimeoutError:
            pass
        finally:
            self._emitted = None

    async def _ack(self, token: str | None, body: dict, _params: Any) -> tuple[int, Any]:
        if token is None or token != self.token:
            return 401, None
        if body["stream"] != self.stream:
            return 409, failure("stream_mismatch", stream=self.stream, latest_seq=self.latest_seq)
        if body["seq"] > self.latest_seq:
            return 409, failure("seq_ahead", latest_seq=self.latest_seq, stream=self.stream, epoch=self.epoch)
        self.acked_seq = max(self.acked_seq, body["seq"])
        return 204, None

    async def _health(self, token: str | None, _body: Any, _params: Any) -> tuple[int, Any]:
        if token is None or token != self.token:
            return 401, None
        return 200, {"state": "fenced" if self.fenced else "ready", "version": self.version, "image_version": "fake"}


class FakeRouter:
    """The ``Transport`` in front of the fake hosts; one ``FakeHost`` per actor name."""

    def __init__(self) -> None:
        self.hosts: dict[str, FakeHost] = {}
        self.timing = TIMING

    def add(self, actor_name: str, session_id: str, **fields: Any) -> FakeHost:
        host = FakeHost(session_id=session_id, **fields)
        self.hosts[actor_name] = host
        return host

    @staticmethod
    def address(actor_name: str) -> ChannelAddress:
        return ChannelAddress(base_url=ROUTER_URL, authority=actor_name, headers=(("ate-target-actor", actor_name),))

    def address_of(self, binding: Any) -> ChannelAddress:
        return self.address(binding.actor_name)

    def client(self) -> ChannelClient:
        return ChannelClient(self)

    async def request(  # noqa: PLR0913  # mirrors RouterTransport.request
        self,
        address: ChannelAddress,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        json: Any = None,  # noqa: A002  # the transport's keyword
        params: Any = None,
        read_timeout: float,
    ) -> httpx.Response:
        host = self.hosts.get(address.authority)
        if host is None:
            raise AssertionError(f"no fake host for {address.authority}")
        status, body = await host.handle(_CALLS[(method, path)], dict(headers), json, params)
        return _response(status, body)


def _response(status: int, body: Any) -> httpx.Response:
    return httpx.Response(status, content=b"" if body is None else json.dumps(body).encode())
