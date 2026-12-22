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

"""E2 protocol client: hello, messages, events, ack and health over a `Transport`.

Every call takes `(address, token, session_id, stream)` and the keyword `version`, the contract version to speak
(`identity.call_identity` builds all five for a binding). `stream` is the caller's current stream (None when it has
none yet): it goes into the body of `send` and `ack`, and is the stream `classify` compares answers with. The client
fixes no version: each call resolves its own through `contract_for`, sends it in `CONTRACT_HEADER` and checks and
clamps with that version's schemas and limits. Requests are checked against the vendored contract before any I/O;
answers go through the Task 5 pipeline. The token is sent only in headers and the hello body, and never logged.

``hello`` and ``send`` carry ``lease_epoch``, the session's owner lease epoch the sender holds (contract 257a937): the
host refuses a lower one than it has accepted with ``409 stale_lease`` (``StaleLease``, which records the epoch sent).
A ``500 state_not_saved`` changed nothing on the host: the same request is sent once more at once
(``STATE_NOT_SAVED_RETRIES``); a second one reaches the caller, which leaves the row pending or the hello due.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from jsonschema import ValidationError

from codemie.clients.codeminions_contract.contract import Contract
from codemie.configs.logger import logger
from codemie.service.codeminions.channel import fence, files_contract
from codemie.service.codeminions.channel.answers import (
    answer_cap,
    classify,
    contract_for,
    decode_answer,
    read_capped,
)
from codemie.service.codeminions.channel.errors import (
    ChannelError,
    ChannelProtocolError,
    ContractUnsupported,
    HostUnavailable,
    InvalidRequest,
    MessageTooLarge,
    StaleLease,
    StateNotSaved,
    log_reason,
)
from codemie.service.codeminions.sandbox.values import ChannelAddress

CHANNEL_HEADER = "Codeminions-Channel"
CONTRACT_HEADER = "Codeminions-Contract"


UNKNOWN_STREAM = "-"  # the shortest id the contract accepts, for checks made before any stream is known
UNKNOWN_LEASE_EPOCH = 1  # the lowest epoch the contract accepts, for checks made before the sender's epoch is known
STATE_NOT_SAVED_RETRIES = 1  # immediate resends of a request answered 500 state_not_saved (it changed nothing)


@dataclass(frozen=True)
class ChannelTiming:
    """The timing and capacity of a transport: the poll margin, the request and pool timeouts and the pool size."""

    wait_margin_s: float
    request_timeout_s: float
    pool_timeout_s: float
    pool_size: int


DEFAULT_TIMING = ChannelTiming(wait_margin_s=10, request_timeout_s=10, pool_timeout_s=5, pool_size=200)


class Transport(Protocol):
    """Sends one E2 request to the address and returns the streamed response; ``timing`` is its own timing."""

    timing: ChannelTiming

    async def request(  # noqa: PLR0913  # address, method, path plus keyword request options
        self,
        address: ChannelAddress,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        json: Any = None,
        params: Any = None,
        read_timeout: float,
    ) -> httpx.Response: ...

    async def close(self) -> None: ...


class UnavailableTransport:
    """A transport with no sandbox platform behind it: every request raises ``HostUnavailable``."""

    timing = DEFAULT_TIMING

    def __init__(self, reason: str = "sandbox channel is not available") -> None:
        self._reason = reason

    # Transport Protocol: async without await, signature fixed by the Protocol it implements
    async def request(  # noqa: PLR0913  # NOSONAR(S7503)
        self,
        address: ChannelAddress,
        method: str,
        path: str,
        *,
        headers: dict[str, str],
        json: Any = None,
        params: Any = None,
        read_timeout: float,
    ) -> httpx.Response:
        del address, method, path, headers, json, params, read_timeout  # named by the Transport contract
        raise HostUnavailable(self._reason)

    # Transport Protocol: async without await, signature fixed by the Protocol it implements
    async def close(self) -> None:  # NOSONAR(S7503)
        return None


def _int_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


@dataclass(frozen=True)
class HelloAnswer:
    version: int
    epoch: int
    latest_seq: int
    oldest_seq: int
    stream: str
    event_max_bytes: int
    # The optional capability names of the host (``file`` when it handles put, delete and snapshot); absent is ().
    parts: tuple[str, ...] = ()
    # The host process's start id, drawn once per start: a changed one means the host restarted, the same one with a
    # changed stream a restore. Absent: unknown (a host that predates it).
    start_id: str | None = None
    # The host's reset generation (``session.reset`` ``reset_epoch`` it persisted; 0 when none) and what it holds of an
    # agent session (``none``, ``recorded``, ``live``). Absent (None): unknown, the hello rule is skipped.
    reset_epoch: int | None = None
    agent_session: str | None = None


class ChannelClient:
    """Typed E2 calls against one router; holds no per-session state."""

    def __init__(self, transport: Transport):
        self._transport = transport

    @property
    def timing(self) -> ChannelTiming:
        """The timing of this client's transport."""
        return self._transport.timing

    async def hello(  # noqa: PLR0913  # the common call identity plus the hello fields
        self,
        address: ChannelAddress,
        token: str,
        session_id: str,
        stream: str | None,
        after_seq: int,
        reclaim: dict[str, str] | None = None,
        *,
        version: int,
        lease_epoch: int,
    ) -> HelloAnswer:
        """Offer contract ``version`` as the owner at ``lease_epoch``; an answer at any other version raises
        ``ContractUnsupported``."""
        contract = contract_for(version)
        body: dict[str, Any] = {
            "contract": contract.version,
            "session_id": session_id,
            "token": token,
            "after_seq": after_seq,
            "lease_epoch": lease_epoch,
        }
        if reclaim is not None:
            body["reclaim"] = reclaim
        _check(contract, "hello", body)
        answer = await self._call(
            "hello",
            contract,
            address,
            token,
            "POST",
            "/v1/hello",
            stream,
            after_seq,
            session_id=session_id,
            json_body=body,
        )
        if answer["version"] != contract.version:
            logger.warning(
                f"CodeMinions channel hello for session {session_id}: host serves contract {answer['version']}, "
                f"client speaks {contract.version}"
            )
            raise ContractUnsupported([answer["version"]])
        return HelloAnswer(
            version=answer["version"],
            epoch=answer["epoch"],
            latest_seq=answer["latest_seq"],
            oldest_seq=answer["oldest_seq"],
            stream=answer["stream"],
            event_max_bytes=answer["event_max_bytes"],
            parts=_names(answer.get("parts")),
            start_id=answer.get("start_id") if isinstance(answer.get("start_id"), str) else None,
            reset_epoch=_int_or_none(answer.get("reset_epoch")),
            agent_session=answer.get("agent_session") if isinstance(answer.get("agent_session"), str) else None,
        )

    def check_message(  # noqa: PLR0913  # collaborators injected explicitly
        self,
        message_id: str,
        kind: str,
        payload: dict[str, Any],
        stream: str | None = UNKNOWN_STREAM,
        *,
        version: int,
        lease_epoch: int = UNKNOWN_LEASE_EPOCH,
    ) -> dict[str, Any]:
        """The pre-send checks of `send`: envelope, payload schema, strict JSON, wire size; returns the body.

        Raises InvalidRequest or MessageTooLarge, exactly as `send` does before it touches the wire. Does no I/O
        and never uses the transport, so a caller that only needs the verdict (the outbox, before it writes a
        row) may build the client with any transport. `stream` and `lease_epoch` join the body the size is measured
        on; before the first hello they are unknown, so the shortest valid values stand in (the real ones add a few
        bytes).
        """
        contract = contract_for(version)
        body = {
            "message_id": message_id,
            "kind": kind,
            "payload": payload,
            "stream": stream,
            "lease_epoch": lease_epoch,
        }
        _check(contract, "message", body)
        if kind in files_contract.FILE_KINDS:  # the adapter checks the vendored schema, then its own invariants
            try:
                files_contract.check_payload(kind, payload)
            except files_contract.FileContractError as e:
                raise InvalidRequest(f"payload of {kind} is not the file contract shape: {e}") from None
        else:
            try:
                contract.check_payload(kind, payload)
            except ValidationError as e:
                raise _invalid(f"payload of {kind}", e) from None
        try:  # serialized as httpx puts it on the wire: UTF-8, no ASCII escapes, strict JSON
            wire = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except ValueError:  # NaN or infinity; a lone surrogate (UnicodeEncodeError)
            raise InvalidRequest("payload not strict JSON") from None
        if len(wire) > contract.limits["message_max_bytes"]:
            raise MessageTooLarge
        return body

    async def send(  # noqa: PLR0913  # the common call identity plus the message fields
        self,
        address: ChannelAddress,
        token: str,
        session_id: str,
        stream: str | None,
        message_id: str,
        kind: str,
        payload: dict[str, Any],
        *,
        version: int,
        lease_epoch: int,
    ) -> bool:
        """Send a message as the owner at ``lease_epoch``; True when the router echoes this message_id as received."""
        body = self.check_message(message_id, kind, payload, stream, version=version, lease_epoch=lease_epoch)
        answer = await self._call(
            "messages",
            contract_for(version),
            address,
            token,
            "POST",
            "/v1/messages",
            stream,
            None,
            session_id=session_id,
            json_body=body,
        )
        return answer["received"] == message_id

    async def events(  # noqa: PLR0913  # the common call identity plus the query fields
        self,
        address: ChannelAddress,
        token: str,
        session_id: str,
        stream: str | None,
        after: int,
        wait: int,
        max: int,  # noqa: A002  # the contract's query name
        *,
        version: int,
    ) -> dict[str, Any]:
        contract = contract_for(version)
        query = contract.clamp_query({"after": after, "wait": wait, "max": max})
        _check(contract, "events_query", query)
        timeout = query["wait"] + self._transport.timing.wait_margin_s
        return await self._call(
            "events",
            contract,
            address,
            token,
            "GET",
            "/v1/events",
            stream,
            after,
            session_id=session_id,
            params=query,
            read_timeout=timeout,
        )

    async def ack(  # noqa: PLR0913  # the common call identity plus the acked seq
        self, address: ChannelAddress, token: str, session_id: str, stream: str | None, seq: int, *, version: int
    ) -> None:
        contract = contract_for(version)
        body = {"seq": seq, "stream": stream}
        _check(contract, "ack", body)
        await self._call(
            "ack", contract, address, token, "POST", "/v1/ack", stream, seq, session_id=session_id, json_body=body
        )

    async def health(
        self, address: ChannelAddress, token: str, session_id: str, stream: str | None, *, version: int
    ) -> dict[str, Any]:
        return await self._call(
            "health", contract_for(version), address, token, "GET", "/v1/health", stream, None, session_id=session_id
        )

    async def _call(  # noqa: PLR0913  # one private helper holds the plumbing of every call
        self,
        call: str,
        contract: Contract,
        address: ChannelAddress,
        token: str,
        method: str,
        path: str,
        stream: str | None,
        position: int | None,
        *,
        session_id: str,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        read_timeout: float | None = None,
    ) -> Any:
        for attempt in range(STATE_NOT_SAVED_RETRIES + 1):
            try:
                return await self._call_once(
                    call,
                    contract,
                    address,
                    token,
                    method,
                    path,
                    stream,
                    position,
                    session_id=session_id,
                    json_body=json_body,
                    params=params,
                    read_timeout=read_timeout,
                )
            except StaleLease as error:
                error.sent_epoch = (json_body or {}).get("lease_epoch")
                raise
            except StateNotSaved:
                if attempt == STATE_NOT_SAVED_RETRIES:
                    raise
                logger.info(f"CodeMinions channel {call} for session {session_id}: state_not_saved, sent again")
        raise AssertionError("unreachable")  # pragma: no cover - the loop returns or raises

    async def _call_once(  # noqa: PLR0913  # the same plumbing as _call, for one attempt
        self,
        call: str,
        contract: Contract,
        address: ChannelAddress,
        token: str,
        method: str,
        path: str,
        stream: str | None,
        position: int | None,
        *,
        session_id: str,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        read_timeout: float | None = None,
    ) -> Any:
        fence.check()
        headers = {CHANNEL_HEADER: token, CONTRACT_HEADER: str(contract.version)}
        timing = self._transport.timing
        read_timeout = timing.request_timeout_s if read_timeout is None else read_timeout
        try:
            # httpx times each read, not the answer: a host trickling bytes must still not hold the call open.
            async with asyncio.timeout(read_timeout + timing.request_timeout_s):
                response = await self._transport.request(
                    address, method, path, headers=headers, json=json_body, params=params, read_timeout=read_timeout
                )
                status = response.status_code
                raw = await read_capped(response, answer_cap(call, status, contract))
            return classify(call, status, decode_answer(call, status, raw), contract, stream, position)
        except ChannelError as e:
            logger.info(
                f"CodeMinions channel {call} for session {session_id} raised {type(e).__name__}: {log_reason(e)}"
            )
            raise
        except TimeoutError:
            logger.warning(f"CodeMinions channel {call} for session {session_id} passed its deadline")
            raise HostUnavailable(f"{call} passed its deadline") from None
        except Exception as e:  # anything else from the transport or the answer still reaches the caller typed
            logger.warning(f"CodeMinions channel {call} for session {session_id} failed: {type(e).__name__}")
            raise ChannelProtocolError(f"{call} failed: {type(e).__name__}") from e


def _names(raw: Any) -> tuple[str, ...]:
    """The part names of a hello answer; absent, or not a list, is text only."""
    if not isinstance(raw, list):
        return ()
    return tuple(name for name in raw if isinstance(name, str))


def _check(contract: Contract, body_name: str, body: dict[str, Any]) -> None:
    try:
        contract.check_envelope(body_name, body)
    except ValidationError as e:
        raise _invalid(body_name, e) from None


def _invalid(what: str, error: ValidationError) -> InvalidRequest:
    """An InvalidRequest naming the schema path and rule that failed, never the offending value."""
    where = "/".join(str(p) for p in error.absolute_path) or "(root)"
    return InvalidRequest(f"{what} fails {error.validator} at {where}")
