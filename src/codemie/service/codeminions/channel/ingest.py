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

"""Ingest of an E2 events answer into the event store (spec Components 6, AC7).

`ingest` admits the whole answer first: at most the requested `max` events, every seq a non-bool int in 1..2**63-1,
the seqs exactly `after+1 .. after+n` and `n <= latest_seq - after`; otherwise nothing is stored and
`ChannelProtocolError` is raised.
Each event is then checked against the contract as a host event and for what PostgreSQL can hold (no NaN or
infinity, no lone surrogate, no U+0000 in any string). An event that fails is stored at its seq as a backend-written
`event.rejected` row, never dropped, so seqs stay contiguous and the ack can advance.
An event that passes is stored as received, except a setup.* kind (`SETUP_KINDS`): the host does not redact, so its
payload is stored with every string passed through `redact_text`.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any, Protocol

from jsonschema import ValidationError

from codemie.clients.codeminions_contract.contract import Contract
from codemie.configs.logger import logger
from codemie.core.text_redaction import redact_values
from codemie.repository.codeminions_event_repository import StoreResult
from codemie.service.codeminions.channel.errors import ChannelProtocolError
from codemie.service.codeminions.event_kinds import BACKEND_ONLY_KINDS
from codemie.service.codeminions.sessions.user_kinds import SETUP_KINDS

SEQ_MAX = 2**63 - 1  # the BIGINT seq column
REJECT_FIELD_MAX = 200
REJECTED_KIND = "event.rejected"
GATEWAY_SOURCE = "gateway"
_NUL = "\x00"


UNREPRESENTABLE = "<unrepresentable>"
TOO_DEEP_REASON = "nested too deeply to check or store"


class EventStore(Protocol):
    def store_events(self, session_id: str, generation: int, events: list[dict[str, Any]]) -> StoreResult: ...


def _seq_ok(seq: Any) -> bool:
    return type(seq) is int and 0 < seq <= SEQ_MAX


def _admission_failure(after: int, answer: dict[str, Any], max_events: int | None) -> str | None:
    """The reason code an answer is refused for, or None when it is admitted."""
    if max_events is not None and len(answer["events"]) > max_events:
        return "beyond_max_events"
    seqs = [e.get("seq") for e in answer["events"]]
    if not all(_seq_ok(seq) for seq in seqs):
        return "seq_out_of_range"
    if seqs != list(range(after + 1, after + 1 + len(seqs))):
        return "seq_not_contiguous"
    if len(seqs) > answer["latest_seq"] - after:
        return "beyond_latest_seq"
    return None


def admit(after: int, answer: dict[str, Any], session_id: str | None = None, max_events: int | None = None) -> None:
    """Refuse an answer with more than `max_events` items, or seqs not exactly `after+1 .. after+n` within
    `latest_seq` and the column range."""
    reason = _admission_failure(after, answer, max_events)
    if reason is not None:
        logger.warning(f"Channel events answer refused: session={session_id} reason={reason}")
        raise ChannelProtocolError(f"events answer refused: {reason}")


def _has_nul(value: Any) -> bool:
    """Whether any str in a decoded JSON value (dict keys, dict values, list items) contains U+0000; iterative."""
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if _NUL in item:
                return True
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


def storable(event: dict[str, Any]) -> bool:
    """Whether the store can hold the event: strict JSON, valid UTF-8, not too deep, and no U+0000 in any string."""
    try:
        json.dumps(event, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError):  # NaN, infinity or a lone surrogate (UnicodeEncodeError); too deep
        return False
    return not _has_nul(event)


def _clip(value: Any) -> str:
    try:
        return repr(value)[:REJECT_FIELD_MAX]
    except RecursionError:
        return UNREPRESENTABLE


def _now() -> str:
    """The backend clock as an RFC 3339 UTC timestamp, like E3 `time` (2026-11-17T10:00:00.000Z)."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def rejected(session_id: str, seq: int, kind: Any, reason: str) -> dict[str, Any]:
    """The gateway `event.rejected` row stored at `seq` in place of a refused host event."""
    return {
        "session": session_id,
        "seq": seq,
        "time": _now(),
        "kind": REJECTED_KIND,
        "source": GATEWAY_SOURCE,
        "payload": {"kind": _clip(kind), "reason": _clip(reason), "parent_id": None},
    }


def _schema_reason(error: ValidationError) -> str:
    """The failed rule and where it sits in the contract schema; never `error.message`, which quotes host values."""
    if not isinstance(error.validator, str):  # a host rule of validate_event: session, source or gateway kind
        return "contract: fails a host-event rule (session, source or gateway kind)"
    where = "/".join(str(part) for part in error.absolute_schema_path) or "(root)"
    return f"contract: fails {error.validator} at schema {where}"


def _refusal(event: dict[str, Any], emitted_as: str, contract: Contract) -> tuple[str, str] | None:
    """Why a host event cannot be stored as received, as (reason code, reason), or None when it can."""
    kind = event.get("kind")
    if isinstance(kind, str) and kind in BACKEND_ONLY_KINDS:
        return "contract", "contract: backend-only event kind is not allowed from host"
    try:
        contract.validate_event(event, origin="host", session=emitted_as)
    except ValidationError as e:
        return "contract", _schema_reason(e)
    except RecursionError:
        return "too_deep", TOO_DEEP_REASON
    if not storable(event):
        return "unstorable", "not storable: NaN, infinity, a lone surrogate or U+0000"
    return None


def redact_setup_event(event: dict[str, Any]) -> dict[str, Any]:
    """A setup.* event as a copy whose payload strings are redacted; any other event as is."""
    if event.get("kind") not in SETUP_KINDS:
        return event
    return {**event, "payload": redact_values(event["payload"])}


def _checked(event: dict[str, Any], session_id: str, contract: Contract, emitted_as: str) -> dict[str, Any]:
    refusal = _refusal(event, emitted_as, contract)
    if refusal is None:
        try:
            return redact_setup_event(event)
        except RecursionError:
            refusal = "too_deep", TOO_DEEP_REASON
    code, reason = refusal
    logger.warning(f"Channel event rejected: session={session_id} seq={event['seq']} reason={code}")
    return rejected(session_id, event["seq"], event.get("kind"), reason)


def _validate_and_store(  # noqa: PLR0913  # the store identity plus the validation identity
    repo: EventStore,
    session_id: str,
    generation: int,
    events: list[dict[str, Any]],
    contract: Contract,
    emitted_as: str,
) -> StoreResult:
    rows = [_checked(event, session_id, contract, emitted_as) for event in events]
    return repo.store_events(session_id, generation, rows)


async def ingest(  # noqa: PLR0913  # signature set by the plan, plus the requested max
    repo: EventStore,
    session_id: str,
    generation: int,
    after: int,
    answer: dict[str, Any],
    contract: Contract,
    max_events: int | None = None,
    bound_session_id: str | None = None,
) -> StoreResult:
    """Admit an events answer (already schema-checked) and store its events, refused ones as `event.rejected`.

    `max_events` is the `max` the events query asked for; None, or a value above it, means the contract's
    `max_events`. `bound_session_id` is the session id the sandbox emits (a fork's binding keeps its source
    session's id): events are validated against it, defaulting to `session_id`, and stored under `session_id`.
    Validation and storage run in a worker thread so a 4 MiB answer never blocks the event loop.
    """
    limit = contract.limits["max_events"]
    admit(after, answer, session_id, limit if max_events is None else min(max_events, limit))
    return await asyncio.to_thread(
        _validate_and_store,
        repo,
        session_id,
        generation,
        answer["events"],
        contract,
        session_id if bound_session_id is None else bound_session_id,
    )
