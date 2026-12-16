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

"""E2 answer pipeline: capped read, decode, schema check, typed failure and the Host-moved rule.

A call reads its answer with `read_capped(response, answer_cap(call, status, contract))`, decodes it with
`decode_answer` (only a status that carries a contract body is decoded) and hands it to `classify`, which returns
the validated body or raises a typed `ChannelError`. Calls are named `hello`, `messages`, `events`, `ack` and
`health`. Caps come from the vendored contract, never from a host answer.
"""

from __future__ import annotations

import json
import ssl
from collections.abc import Callable
from functools import cache
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import httpx
from jsonschema import ValidationError

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.clients.codeminions_contract.contract import E2_FAILURES, Contract
from codemie.configs.logger import logger
from codemie.service.codeminions.channel import files_contract
from codemie.service.codeminions.channel.errors import (
    ChannelError,
    ChannelProtocolError,
    ChannelUnauthorized,
    ContractNotServed,
    ContractUnsupported,
    FilePutRefused,
    Fenced,
    HostMoved,
    HostRefused,
    HostUnavailable,
    InvalidRequest,
    MessageTooLarge,
    SeqAhead,
    SeqGap,
    StaleLease,
    StateNotSaved,
    StreamMismatch,
)

if TYPE_CHECKING:
    from codemie.rest_api.models.codeminions import CodeMinionsBinding

SMALL_ANSWER_CAP = 64 * 1024

# The success status of each call and the E2_BODIES name of its answer (None: the answer has no body).
_SUCCESS: dict[str, tuple[int, str | None]] = {
    "hello": (200, "hello_answer"),
    "messages": (202, "message_answer"),
    "events": (200, "events_answer"),
    "ack": (204, None),
    "health": (200, "health"),
}

# Statuses whose answer has no body: the typed error is the status alone.
_BODYLESS: dict[int, Callable[[], ChannelError]] = {
    HTTPStatus.UNAUTHORIZED: ChannelUnauthorized,
    HTTPStatus.REQUEST_ENTITY_TOO_LARGE: MessageTooLarge,
    HTTPStatus.SERVICE_UNAVAILABLE: HostUnavailable,
}

# 4xx statuses outside the contract that say "try again later" rather than "never": transient, like a 503.
_TRANSIENT_4XX = frozenset({HTTPStatus.REQUEST_TIMEOUT, HTTPStatus.TOO_MANY_REQUESTS})

# Failure code -> (status it comes with, builder from the validated body).
_FAILURES: dict[str, tuple[int, Callable[[dict], ChannelError]]] = {
    "fenced": (409, lambda _: Fenced()),
    "seq_gap": (409, lambda b: SeqGap(b["oldest_seq"], b["latest_seq"])),
    "seq_ahead": (409, lambda b: SeqAhead(b["latest_seq"], b["stream"], b.get("epoch"))),
    "stream_mismatch": (409, lambda b: StreamMismatch(b["stream"], b["latest_seq"])),
    "stale_lease": (409, lambda b: StaleLease(b["lease_epoch"])),
    "invalid_request": (400, lambda b: InvalidRequest(b["detail"])),
    "contract_unsupported": (400, lambda b: ContractUnsupported(b["versions"])),
}


@cache
def contract_for(version: int) -> Contract:
    """The vendored contract of one version, loaded once per process."""
    return contract_module.load(version)


def served_versions() -> list[int]:
    """Every version the vendored contract index lists, sorted: the versions this build serves.

    Kept here rather than in the vendored ``contract`` module, which must stay byte-identical to its PIN.
    """
    return sorted(int(v) for v in contract_module._index().get("versions", {}))  # noqa: SLF001  # vendored module has no public reader for the listed versions


def served(version: int | None) -> bool:
    """Whether this build serves ``version`` (its ``current()`` when None): the rule ``speaking_version`` applies."""
    return (contract_module.current() if version is None else version) in served_versions()


def speaking_version(binding: CodeMinionsBinding | None) -> int:
    """The contract version a binding speaks: its stored ``contract_version``, else this build's ``current()``.

    A stored version the contract index does not list raises ``ContractNotServed``: ``newer`` when it is above
    ``current()``, retired when it is below the oldest listed version. A served version is loaded via
    ``contract_for`` before it is returned, so an unusable entry still raises its ``ContractError``.
    """
    stored = binding.contract_version if binding is not None else None
    version = contract_module.current() if stored is None else stored
    if not served(version):
        raise ContractNotServed(version, newer=version > contract_module.current())
    contract_for(version)
    return version


def answer_cap(call: str, status: int, contract: Contract) -> int:
    """Read cap of an answer: the version's answer_max_bytes for a 2xx events answer, the small cap otherwise."""
    if call == "events" and HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
        return contract.limits["answer_max_bytes"]
    return SMALL_ANSWER_CAP


async def read_capped(response: httpx.Response, cap: int) -> bytes:
    """Read a streamed answer up to `cap` bytes, abandoning it past the cap; always closes the response.

    Requests ask for `Accept-Encoding: identity`; an answer that is content-encoded anyway is refused before any byte
    is read, so the cap bounds the bytes held in memory and no compressed body is ever inflated.
    """
    chunks: list[bytes] = []
    size = 0
    try:
        if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
            raise ChannelProtocolError("answer is content-encoded")
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > cap:
                raise ChannelProtocolError(f"answer exceeds {cap} bytes")
            chunks.append(chunk)
    except httpx.DecodingError as e:
        logger.warning(f"Channel answer read failed: {type(e).__name__}")
        raise ChannelProtocolError("answer body could not be decoded") from None
    except (httpx.TransportError, ssl.SSLError) as e:
        # A transport maps the read errors it knows (a router TLS alert) to typed channel errors before this point.
        logger.warning(f"Channel answer read failed: {type(e).__name__}")
        raise HostUnavailable("answer read failed") from e
    finally:
        await response.aclose()
    return b"".join(chunks)


def decode(raw: bytes) -> Any:
    """Parse an answer body; an empty body is None. Bad JSON, bad UTF-8 or too deep nesting is a protocol error."""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError) as e:
        raise ChannelProtocolError(f"answer is not decodable JSON ({type(e).__name__})") from None


def decode_answer(call: str, status: int, raw: bytes) -> Any:
    """``decode`` the answer only when its status carries a contract body: the call's success status, the ``400``
    and ``409`` failures and a ``500`` (the host's ``state_not_saved``; a body that does not decode is dropped, so a
    bare or platform ``500`` stays a protocol error). Any other status is typed by the status alone
    (``_typed_error``), so its body is not read.

    The contract's ``401``, ``413`` and ``503`` have no body, yet the sandbox platform's router answers them with its
    own text body; the README expects such "a platform ``503`` (for example at suspend)". Decoding that text raised
    ``ChannelProtocolError`` for the ack the poller sends while the phase-switch snapshot suspends the actor, once
    per session right after ``setup.done`` (stand fix 2). The dropped body is logged at debug only."""
    success = _SUCCESS.get(call)
    if (success is not None and status == success[0]) or status in (HTTPStatus.BAD_REQUEST, HTTPStatus.CONFLICT):
        return decode(raw)
    if status == HTTPStatus.INTERNAL_SERVER_ERROR and raw:  # the host's state_not_saved body; any other is ignored
        try:
            return decode(raw)
        except ChannelProtocolError:
            logger.debug(f"Channel answer body ignored: call={call} status={status} bytes={len(raw)}")
            return None
    if raw:
        logger.debug(f"Channel answer body ignored: call={call} status={status} bytes={len(raw)}")
    return None


def classify(  # noqa: PLR0913  # signature set by the plan: the answer plus the caller's stream and position
    call: str,
    status: int,
    body: Any,
    contract: Contract,
    stream: str | None,
    position: int | None,
) -> Any:
    """Check an answer and return its body, or raise its typed error (wrapped in HostMoved when the host moved).

    Order: schema check, typed error, Host-moved rule, then raise or return. `stream` None skips the stream
    comparison; `position` None skips the latest_seq comparison.
    """
    if call not in _SUCCESS:
        raise ValueError(f"unknown channel call {call!r}")
    error = _typed_error(call, status, body, contract)
    if _host_moved(call, status, body, stream, position):
        raise _moved_error(call, status, body, error)
    if error is not None:
        raise error
    return body


def _typed_error(call: str, status: int, body: Any, contract: Contract) -> ChannelError | None:
    """Validate the body against its schema and build the typed error of a failure answer (None for a success)."""
    ok_status, body_name = _SUCCESS[call]
    if status == ok_status:
        _check_success(call, status, body, body_name, contract)
        return None
    if status in _BODYLESS:
        return _BODYLESS[status]()
    if status in (400, 409):
        return _failure(call, status, body, contract)
    if status == HTTPStatus.INTERNAL_SERVER_ERROR and _state_not_saved(body, contract):
        return StateNotSaved(f"{call} answer {status}: state_not_saved")
    if status in _TRANSIENT_4XX:
        return HostUnavailable(f"{call} answer {status}")
    if HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR:
        logger.warning(f"Channel request refused: call={call} status={status}")
        return HostRefused(status)
    raise _protocol_error(call, status, "unexpected status")


def _check_success(call: str, status: int, body: Any, body_name: str | None, contract: Contract) -> None:
    if body_name is None:
        if body is not None:
            raise _protocol_error(call, status, "unexpected body")
        return
    try:
        contract.check_envelope(body_name, body)
    except ValidationError:
        raise _protocol_error(call, status, "answer breaks its schema") from None


def _failure(call: str, status: int, body: Any, contract: Contract) -> ChannelError:
    code = body.get("code") if isinstance(body, dict) else None
    if code == files_contract.REFUSAL_PUT_FAILED and status == HTTPStatus.CONFLICT:
        return _put_failed(call, status, body)
    row = _FAILURES.get(code) if isinstance(code, str) else None
    if row is None or row[0] != status:
        raise _protocol_error(call, status, "unknown failure code")
    try:
        contract.validator(f"{E2_FAILURES}#/$defs/{code}").validate(body)
    except ValidationError:
        raise _protocol_error(call, status, f"{code} body breaks its schema") from None
    return row[1](body)


def _put_failed(call: str, status: int, body: Any) -> FilePutRefused:
    """The file-contract refusal ``put_failed`` on a messages answer: a refusal of one file. A body that names its file
    id gives it. A body that names none refuses the put this answer belongs to: the answer comes to the request that
    carried the put's message id, so the refusal is correlated by that message id, not by the body."""
    if not isinstance(body, dict) or "file_id" not in body:
        return FilePutRefused(None)
    try:
        refused = files_contract.parse_refusal(body)
    except files_contract.FileContractError:
        raise _protocol_error(call, status, "put_failed file id is not a string") from None
    return FilePutRefused(refused.file_id if refused is not None else None)


def _state_not_saved(body: Any, contract: Contract) -> bool:
    """Whether a 500 carries the host's ``state_not_saved`` body (contract 257a937); any other 500 stays a protocol
    error."""
    if not isinstance(body, dict) or body.get("code") != "state_not_saved":
        return False
    try:
        contract.validator(f"{E2_FAILURES}#/$defs/state_not_saved").validate(body)
    except ValidationError:
        return False
    return True


def _host_moved(call: str, status: int, body: Any, stream: str | None, position: int | None) -> bool:
    """The Host-moved rule (contract README, Host moved): a 401 off hello, another stream, or latest_seq behind."""
    if status == HTTPStatus.UNAUTHORIZED:
        return call != "hello"
    if not isinstance(body, dict):
        return False
    body_stream = body.get("stream")
    latest = body.get("latest_seq")
    other_stream = stream is not None and body_stream is not None and body_stream != stream
    behind = position is not None and isinstance(latest, int) and latest < position
    return other_stream or behind


def _moved_error(call: str, status: int, body: Any, error: ChannelError | None) -> HostMoved:
    """HostMoved with the body's stream and latest_seq, the typed error as cause, and a 200 hello's answer."""
    logger.warning(f"Channel host moved: call={call} status={status} cause={type(error).__name__}")
    if not isinstance(body, dict):
        return HostMoved(None, None, cause=error)
    answer = body if call == "hello" and status == HTTPStatus.OK else None
    return HostMoved(body.get("stream"), body.get("latest_seq"), cause=error, answer=answer)


def _protocol_error(call: str, status: int, reason: str) -> ChannelProtocolError:
    logger.warning(f"Channel protocol error: call={call} status={status} reason={reason}")
    return ChannelProtocolError(f"{call} answer {status}: {reason}")
