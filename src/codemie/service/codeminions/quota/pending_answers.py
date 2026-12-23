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

"""The durable answer while stopped (AC9): the owner's answer to the question a ``limit``-stopped session is waiting on
is kept in ``codeminions_pending_answers`` with no sandbox, and handed to the session once it continues.

``store`` takes only the question id and the answer: the question's text and kind come from the session's own events,
never from the client. A protected-action approval is never stored (it needs a fresh approval under ordinary
authorization once the session runs). ``apply`` claims each unapplied row with ``UPDATE ... WHERE applied_at IS NULL``
and writes it as a user message and its outbox row in the caller's transaction, so a crash before the commit leaves the
row unapplied and the answer is retried. Clear deletes the session’s pending answers in the same transaction.
Answers are user content: nothing here logs their text.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from codemie.rest_api.models.codeminions import CodeMinionsSession, CodeMinionsSessionEvent, utcnow
from codemie.rest_api.models.codeminions_quota import CodeMinionsPendingAnswer
from codemie.service.codeminions.channel.content import MessageContent
from codemie.service.codeminions.event_kinds import (
    AGENT_QUESTION,
    AGENT_TURN_END,
    USER_ANSWER,
    USER_MESSAGE,
    is_shutdown_turn_end,
)
from codemie.service.codeminions.sessions.events import record_user_input_in
from codemie.service.codeminions.sessions.refusals import ApprovalNotStorable, QuestionClosed, QuestionUnknown

if TYPE_CHECKING:
    from codemie.service.codeminions.sessions.host_channel import HostChannel

_P = CodeMinionsPendingAnswer
_E = CodeMinionsSessionEvent
# Question ids the platform keeps for approvals (a tool approval, a gateway decision): never an agent's own question.
_APPROVAL_PREFIXES = ("apr-", "gw:")
# What closes an asked question in the journal: the user's reply or the agent's turn end.
_CLOSERS = (AGENT_QUESTION, USER_MESSAGE, USER_ANSWER, AGENT_TURN_END)
_HOST_MESSAGE_KIND = "session.message"


def question_text(payload: Any) -> str:
    """The text of an ``agent.question`` payload: its questions' texts, one per line; empty when there is none."""
    questions = payload.get("questions") if isinstance(payload, dict) else None
    texts = [q.get("question") for q in questions if isinstance(q, dict)] if isinstance(questions, list) else []
    return "\n".join(text for text in texts if isinstance(text, str) and text)


def _asked(db: Session, session_id: str, question_id: str) -> CodeMinionsSessionEvent | None:
    """The newest ``agent.question`` event of the session that asked ``question_id``."""
    rows = db.exec(select(_E).where(_E.session_id == session_id, _E.kind == AGENT_QUESTION).order_by(_E.ordinal.desc()))
    return next(
        (r for r in rows if isinstance(r.payload, dict) and r.payload.get("question_id") == question_id),
        None,
    )


def _is_open(db: Session, session_id: str, asked: CodeMinionsSessionEvent) -> bool:
    """The question is the session's open one: no reply or turn end and no newer question follows it. A shutdown turn
    end (``stopReason: cancelled``) is not a closer."""
    rows = db.exec(
        select(_E.ordinal, _E.kind, _E.payload)
        .where(_E.session_id == session_id, _E.kind.in_(_CLOSERS), _E.ordinal >= asked.ordinal)
        .order_by(_E.ordinal.desc())
    )
    newest = next((ordinal for ordinal, kind, payload in rows if not is_shutdown_turn_end(kind, payload)), None)
    return newest == asked.ordinal


def store(db: Session, session_id: str, question_id: str, answer: str, file_names: Sequence[str] = ()) -> bool:
    """Keep ``answer`` for the session's open question ``question_id``, in the caller's transaction (the caller
    commits). A repeat answer to the same question replaces the kept one while it is not applied yet (the user's
    correction wins, with its attachment names ``file_names``); False when the kept answer was already applied (the
    question is answered). ``ApprovalNotStorable`` for an approval id,
    ``QuestionUnknown`` when the session never asked it, ``QuestionClosed`` when it is not open."""
    if question_id.startswith(_APPROVAL_PREFIXES):
        raise ApprovalNotStorable(f"Question {question_id} is an approval and cannot be answered while stopped")
    # Serialize with Clear so a late answer cannot resurrect content from the previous epoch.
    reset_seq = db.exec(
        select(CodeMinionsSession.reset_seq).where(CodeMinionsSession.id == session_id).with_for_update()
    ).one_or_none()
    kept = db.exec(select(_P).where(_P.session_id == session_id, _P.question_id == question_id)).first()
    if kept is not None:
        if kept.applied_at is not None:
            return False
        kept.answer = answer
        kept.file_names = list(file_names) or None
        db.add(kept)
        db.flush()
        return True
    asked = _asked(db, session_id, question_id)
    if asked is None:
        raise QuestionUnknown(f"Session {session_id} has no question {question_id}")
    if (reset_seq is not None and asked.ordinal <= reset_seq) or not _is_open(db, session_id, asked):
        raise QuestionClosed(f"Question {question_id} of session {session_id} is not open")
    try:
        with db.begin_nested():  # a concurrent identical store loses to the unique key and is the same no-op
            db.add(
                _P(
                    session_id=session_id,
                    question_id=question_id,
                    question_text=question_text(asked.payload),
                    answer=answer,
                    file_names=list(file_names) or None,
                )
            )
            db.flush()
    except IntegrityError:
        return False
    return True


def _rebuilt_text(db: Session, row: CodeMinionsPendingAnswer) -> str:
    """The row's question text; read again from the session's events when the stored one is empty."""
    if row.question_text:
        return row.question_text
    asked = _asked(db, row.session_id, row.question_id)
    return "" if asked is None else question_text(asked.payload)


def _input(text: str, answer: str) -> MessageContent:
    """What the session is told: the question it had asked (its id is unknown after a restore) and the answer."""
    return MessageContent.of_text(f"Question: {text}\nAnswer: {answer}" if text else f"Answer: {answer}")


def apply(db: Session, host: HostChannel, session_id: str) -> int:
    """Hand the session's unapplied answers to it as user messages, oldest first, in the caller's transaction ``db``:
    each row is claimed with ``UPDATE ... WHERE applied_at IS NULL`` (a row another worker claimed is skipped) and its
    user event and ``session.message`` outbox row are written through ``record_user_input_in``. Never commits: a crash
    before the caller's commit rolls the claim back and the answer is retried; the caller commits, then delivers.
    Returns the number written."""
    rows = db.exec(
        select(_P).where(_P.session_id == session_id, _P.applied_at.is_(None), _P.answer.is_not(None)).order_by(_P.id)
    ).all()
    written = 0
    for row in rows:
        claim = db.exec(update(_P).where(_P.id == row.id, _P.applied_at.is_(None)).values(applied_at=utcnow()))
        if claim.rowcount != 1:
            continue
        content = _input(_rebuilt_text(db, row), row.answer or "")
        if row.file_names:  # the chat shows the kept message's attachments again when it is reopened
            content = content.with_extra({"file_names": list(row.file_names)})
        record_user_input_in(
            db, host, session_id, (USER_MESSAGE, content.stored()), (_HOST_MESSAGE_KIND, content.payload())
        )
        written += 1
    return written


def drop(db: Session, session_id: str) -> int:
    """Delete the session's pending answers, applied or not, in the caller's transaction; the number deleted.

    Public so that the session reset flow (EPMCDME-19144) calls it: Clear on a limit-stopped session must delete the
    answers the user kept (user content must not outlive a Clear). Nothing in this change blocks a Clear of a
    limit-stopped session; the call is wired there, not here."""
    return db.exec(delete(_P).where(_P.session_id == session_id)).rowcount
