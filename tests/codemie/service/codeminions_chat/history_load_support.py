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

"""Builds a chat whose CodeMinions session holds N finished history entries, for the history load-cost tests.

Each entry is one user input followed by agent work: a tool call, its subagent's text (tagged with the tool call), the
main agent's answer and a turn end. The first entry also holds an approval decided by the user (scope without a
setting, so no alias lookup) and the turn its note ran, so every batched lookup of the materializer runs: the
sessions, the markers, the turn pairing, the visible events, the approvals by id and the tool-call ordinals."""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

from sqlalchemy import delete, event
from sqlmodel import Session

from codemie.core.constants import ChatRole
from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository, StoreResult
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import CodeMinionsSession
from codemie.rest_api.models.conversation import Conversation, GeneratedMessage, HistoryRef
from codemie.service.codeminions import wiring as core_wiring
from codemie.repository.codeminions_turn_boundaries import ENTRY_OPENING_KINDS
from codemie.service.codeminions_chat.codeminion_turn_materializer import (
    CODEMINION_REF_KIND,
    entry_keys,
    input_ref,
    materialize_codeminion_turns,
)
from tests.codemie.codeminions_approval_rows import approval_row
from tests.codemie.service.codeminions_chat.store_support import add_chat, real_store

USER = "u-1"
ASSISTANT = "a-1"
_EVENTS_PER_ENTRY = 5


def _event(seq: int, kind: str, payload: dict, source: str = "agent") -> dict:
    return {"seq": seq, "time": "2026-12-01T00:00:00Z", "kind": kind, "source": source, "payload": payload}


def _update(seq: int, update: dict[str, Any]) -> dict:
    return _event(seq, "agent.update", {"update": update})


def _text(text: str, parent: str | None = None) -> dict[str, Any]:
    update: dict[str, Any] = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    if parent is not None:
        update["_meta"] = {"claudeCode": {"parentToolUseId": parent}}
    return update


def _entry_events(seq: int, entry: int) -> list[dict]:
    tool_call = f"tc-{entry}"
    return [
        _event(seq, "user.message", {"text": f"q{entry}"}, "user"),
        # rawInput: a real tool call has arguments, and a thought with none is dropped by `filter_thoughts`
        _update(
            seq + 1,
            {
                "sessionUpdate": "tool_call",
                "toolCallId": tool_call,
                "title": "Explore",
                "rawInput": {"query": f"q{entry}"},
            },
        ),
        _update(seq + 2, _text(f"sub{entry}", parent=tool_call)),
        _update(seq + 3, _text(f"a{entry}")),
        _event(seq + 4, "agent.turn_end", {"stopReason": "end_turn"}),
    ]


def _approval(seq: int, approval_id: str) -> list[dict]:
    """An approval decided after the turn ended, and the turn the host runs for the decision's note."""
    requested = {"approval_id": approval_id, "kind": "git.push", "scope": {"ref": "main"}}
    decided = {"approval_id": approval_id, "decision": "approved"}
    return [
        _event(seq, "approval.requested", requested, "gateway"),
        _event(seq + 1, "approval.decided", decided, "gateway"),
        _event(seq + 2, "agent.turn_end", {"stopReason": "end_turn"}),
    ]


def _pair(session_id: str, ordinal: int, index: int) -> list[GeneratedMessage]:
    ref = HistoryRef(kind=CODEMINION_REF_KIND, ref=input_ref(session_id, ordinal))
    date = datetime(2026, 12, 1, tzinfo=timezone.utc)
    return [
        GeneratedMessage(
            role=ChatRole.USER, message=f"stored {index}", history_index=index, date=date, history_ref=ref
        ),
        GeneratedMessage(role=ChatRole.ASSISTANT, history_index=index, date=date, history_ref=ref),
    ]


def seed_finished_entries(engine, entries: int) -> tuple[str, str]:
    """A chat and a session with ``entries`` finished entries, the history holding every reference pair, then one
    more input (unreferenced) so the last referenced entry is finished. Must run inside ``minion_store``. Returns
    (chat_id, session_id)."""
    core_wiring._current = None
    chat = f"c-{uuid.uuid4()}"
    session = CodeMinionsSessionRepository(engine=engine).insert_session(
        user_id=USER, task="fix the bug", configuration={}, assistant_id=ASSISTANT, conversation_id=chat
    )
    approval_id = f"apr-{chat}"
    decided_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
    with Session(engine) as db:
        db.add(
            approval_row(
                id=approval_id,
                session_id=session.id,
                kind="git.push",
                scope={"ref": "main"},
                scope_hash=approval_id,
                state="approved",
                decided_at=decided_at,
                expires_at=decided_at + timedelta(minutes=5),
            )
        )
        db.commit()
    events = CodeMinionsEventRepository(engine=engine)
    assert events.open_generation(session.id, 0, "st-1", 0) is True
    batch: list[dict] = []
    seq = 1
    for entry in range(entries):
        batch += _entry_events(seq, entry)
        seq += _EVENTS_PER_ENTRY
        if entry == 0:
            batch += _approval(seq, approval_id)
            seq += 3
    batch.append(_event(seq, "user.message", {"text": "next"}, "user"))
    for start in range(0, len(batch), 300):
        assert events.store_events(session.id, 1, batch[start : start + 300]) == StoreResult.STORED
    ordinals = entry_keys(events.markers([session.id], ENTRY_OPENING_KINDS))[:entries]
    history = [message for index, ordinal in enumerate(ordinals) for message in _pair(session.id, ordinal, index)]
    add_chat(engine, id=chat, conversation_id=chat, history=history)
    return chat, session.id


def remove_chat(engine, chat: str, session_id: str) -> None:
    with Session(engine) as db:
        db.exec(delete(CodeMinionsSession).where(CodeMinionsSession.id == session_id))
        row = db.get(Conversation, chat)
        if row:
            db.delete(row)
        db.commit()


def stored_chat(engine, chat: str) -> Conversation:
    """The chat row as stored, its history not expanded."""
    with Session(engine) as db:
        row = db.get(Conversation, chat)
        db.expunge(row)
        return row


def timed_materialize(engine, chat: str) -> tuple[list[GeneratedMessage], list[str], float]:
    """The materializer alone over the stored chat's whole history: the expanded history, the statements it ran on
    ``engine`` and its wall time in seconds."""
    conversation = stored_chat(engine, chat)
    with Statements(engine) as statements:
        started = time.perf_counter()
        history = materialize_codeminion_turns(list(conversation.history), conversation)
        elapsed = time.perf_counter() - started
    return history, statements.seen, elapsed


class Statements:
    """Counts the statements an engine executes while the block runs."""

    def __init__(self, engine) -> None:
        self.seen: list[str] = []
        self._engine = engine

    def __enter__(self):
        event.listen(self._engine, "before_cursor_execute", self._record)
        return self

    def __exit__(self, *exc) -> None:
        event.remove(self._engine, "before_cursor_execute", self._record)

    def _record(self, conn, cursor, statement, parameters, context, executemany) -> None:
        self.seen.append(statement)


@contextmanager
def minion_store(engine):
    with real_store(engine), patch("codemie.service.external_agent.turns.is_replay_v2_enabled", return_value=True):
        yield
