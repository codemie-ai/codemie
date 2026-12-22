# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Opaque cursor for the conversation live feed.

Wire format: base64url without padding of ``<version byte><compact JSON object>``. Clients echo the string back
unparsed. The JSON object uses short keys; unknown keys are ignored on decode, so a later optional field is a
codec-local addition and needs no version bump (only an incompatible change does).

Each live source has its own position (``p``: source name -> position), so a source added later neither skips nor
replays another's items. A cursor is bound to the conversation it was issued for (``c``: a short hash of its id), so
one sent to another conversation's feed is refused (422) instead of skipping or replaying that conversation's frames.
The seen decision ids are capped at ``MAX_SEEN_DECISIONS``: a longer list is refused rather than queried on every
re-scan.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field

from codemie.core.exceptions import ExtendedHTTPException

CURSOR_VERSION = 2

_KEY_POSITIONS = "p"
_KEY_SEEN_DECISIONS = "d"
_KEY_STATE_MARKER = "s"
_KEY_DECISION_MARKER = "h"
_KEY_CONVERSATION = "c"
_KEY_DECISION_STATES = "o"
# The most decision ids a cursor may carry; far above the open and recently closed items of one conversation.
MAX_SEEN_DECISIONS = 1000
MAX_SOURCES = 32


@dataclass(frozen=True)
class FeedCursor:
    # Last position delivered per live source (source name -> position); a source absent has none yet.
    positions: dict[str, int] = field(default_factory=dict)
    # Decision item ids the client last saw, sorted for stable output.
    seen_decision_ids: tuple[str, ...] = ()
    # Marker of the last ``conversation_state`` delivered; None before any (the next page then carries one).
    state_marker: str | None = None
    # Short hash of the open decision items (id, state) last delivered; None when none were open.
    decision_marker: str | None = None
    # State of each decision item open when the cursor was issued (item id -> state): a stream resumed on it does not
    # send an open item again while its state is the one the client holds.
    decision_states: dict[str, str] = field(default_factory=dict)


def _invalid(details: str) -> ExtendedHTTPException:
    return ExtendedHTTPException(code=422, message="Invalid feed cursor", details=details)


def _conversation_tag(conversation_id: str) -> str:
    return hashlib.sha256(conversation_id.encode()).hexdigest()[:16]


def encode_cursor(cursor: FeedCursor, conversation_id: str | None = None) -> str:
    """The cursor string; with ``conversation_id`` it is bound to that conversation."""
    payload: dict[str, object] = {
        _KEY_POSITIONS: dict(sorted(cursor.positions.items())),
        _KEY_SEEN_DECISIONS: sorted(set(cursor.seen_decision_ids)),
    }
    if conversation_id is not None:
        payload[_KEY_CONVERSATION] = _conversation_tag(conversation_id)
    if cursor.state_marker is not None:
        payload[_KEY_STATE_MARKER] = cursor.state_marker
    if cursor.decision_marker is not None:
        payload[_KEY_DECISION_MARKER] = cursor.decision_marker
    if cursor.decision_states:
        payload[_KEY_DECISION_STATES] = dict(sorted(cursor.decision_states.items()))
    body = bytes([CURSOR_VERSION]) + json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(body).rstrip(b"=").decode("ascii")


def _positions(value: object) -> dict[str, int]:
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > MAX_SOURCES:
        raise _invalid("bad positions")
    for name, position in value.items():
        if not isinstance(name, str) or isinstance(position, bool) or not isinstance(position, int) or position < 0:
            raise _invalid("bad positions")
    return dict(value)


def _seen_ids(seen: object) -> list[str]:
    if not isinstance(seen, list) or not all(isinstance(i, str) for i in seen):
        raise _invalid("bad decision ids")
    if len(seen) > MAX_SEEN_DECISIONS:
        raise _invalid("too many decision ids")
    return seen


def _decision_states(states: object) -> dict[str, str]:
    if (
        not isinstance(states, dict)
        or len(states) > MAX_SEEN_DECISIONS
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in states.items())
    ):
        raise _invalid("bad decision states")
    return states


def decode_cursor(token: str, conversation_id: str | None = None) -> FeedCursor:
    """Parse a cursor string; raises ExtendedHTTPException(422) when malformed, of another version or, with
    ``conversation_id``, not bound to that conversation."""
    try:
        raw = base64.urlsafe_b64decode(token.rstrip("=") + "=" * (-len(token.rstrip("=")) % 4))
    except ValueError as e:
        raise _invalid("not base64url") from e
    if not raw:
        raise _invalid("empty")
    if raw[0] != CURSOR_VERSION:
        raise _invalid("unsupported version")
    try:
        payload = json.loads(raw[1:])
    except ValueError as e:
        raise _invalid("bad payload") from e
    if not isinstance(payload, dict):
        raise _invalid("bad payload")

    positions = _positions(payload.get(_KEY_POSITIONS))
    seen = _seen_ids(payload.get(_KEY_SEEN_DECISIONS, []))
    if conversation_id is not None and payload.get(_KEY_CONVERSATION) != _conversation_tag(conversation_id):
        raise _invalid("issued for another conversation")
    marker = payload.get(_KEY_STATE_MARKER)
    if marker is not None and not isinstance(marker, str):
        raise _invalid("bad state marker")
    decision_marker = payload.get(_KEY_DECISION_MARKER)
    if decision_marker is not None and not isinstance(decision_marker, str):
        raise _invalid("bad decision marker")
    states = _decision_states(payload.get(_KEY_DECISION_STATES, {}))
    return FeedCursor(
        positions=positions,
        seen_decision_ids=tuple(sorted(set(seen))),
        state_marker=marker,
        decision_marker=decision_marker,
        decision_states=dict(states),
    )
