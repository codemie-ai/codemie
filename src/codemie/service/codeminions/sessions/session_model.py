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

"""The one answer to "which model does this CodeMinion session's agent run on" (EPMCDME-19144).

Every ``user.message`` event records the ``options.model`` it carried (``MessageContent.stored``), so the model of a
session is the model of its latest such input after the chat's last Clear.
The first message after a Clear, a replace and the model of an ended turn all ask this function, so none of them
infers the model from the chat's pick.
"""

from __future__ import annotations

from sqlalchemy import and_, or_
from sqlmodel import Session, select

from codemie.repository.codeminions_agent_contexts import NOT_DELIVERED
from codemie.rest_api.models.codeminions import CodeMinionsOutboxMessage, CodeMinionsSession, CodeMinionsSessionEvent
from codemie.service.codeminions.event_kinds import USER_MESSAGE

_E = CodeMinionsSessionEvent
_O = CodeMinionsOutboxMessage


def is_after_clear(session: CodeMinionsSession, ordinal: int) -> bool:
    """Whether ``ordinal`` (an event ordinal or an entry key) comes after the session's last Clear. ``reset_seq`` None
    or 0 is a chat never cleared: everything is after, the virtual entry (key 0) included; once cleared, key 0 is
    before the Clear."""
    cleared = session.reset_seq
    return not cleared or ordinal > cleared


def session_model(db: Session, session: CodeMinionsSession, upto: int | None = None) -> str | None:
    """The model of the latest ``user.message`` after ``session.reset_seq`` (and, when ``upto`` is given, at an
    ordinal at or below it) that carried one, leaving out an input whose outbox row is refused or lost (the host never
    got it); None when none carried one (every message the chat sends does, and so does the first one). Read through
    the caller's ``db``."""
    carried = _E.payload["options"]["model"].astext
    statement = (
        select(carried)
        .outerjoin(_O, and_(_O.session_id == _E.session_id, _O.message_id == _E.payload["message_id"].astext))
        .where(
            _E.session_id == session.id,
            _E.kind == USER_MESSAGE,
            _E.ordinal > (session.reset_seq or 0),
            carried.is_not(None),
            or_(_O.state.is_(None), _O.state.not_in(NOT_DELIVERED)),
        )
        .order_by(_E.ordinal.desc())
        .limit(1)
    )
    if upto is not None:
        statement = statement.where(_E.ordinal <= upto)
    model = db.exec(statement).first()
    return model if isinstance(model, str) and model else None
