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

"""Who is calling: the session behind a sandbox actor (EPMCDME-17376 codes against this module; keep it stable).

``caller_by_actor`` answers only for the session's CURRENT binding (its newest open binding, the one hello, the poller
and messages use) whose uid matches. The old actor during a replace, an ended binding, a NULL uid and an unknown name
all give ``None``: snapshot hooks (``CodeMinionsSessionRepository.binding_by_actor``) still resolve the old actor
during a replace, but credentials must not. One database read per call, off the event loop, never cached.

``caller_snapshot_by_actor`` is the gateway's read under the same rule: one statement that also brings the owner
(``load_user_by_id`` rules), the phase's setting rows and the session's public host group ids (on the session row), so a
resolved request reads the database once.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Mapping
from concurrent.futures import Executor
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING

from codemie.configs.logger import logger
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.repository.caller_snapshot import CallerRows
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import CodeMinionsSession, SessionPhase, SessionState
from codemie.rest_api.models.settings import Settings
from codemie.service.user.user_by_id_loader import user_lookup_from_rows

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

_PHASES = ("setup", "work")


@dataclass(frozen=True)
class SessionCaller:
    session_id: str
    user_id: str
    project: str | None
    phase: SessionPhase
    setting_ids: Mapping[str, tuple[str, ...]]  # {"setup": (...), "work": (...)}; empty tuples if none
    revoked: bool
    state: SessionState
    turn_id: str | None  # the session's current turn id; None while it has none
    tool_call_policy: ToolCallPolicy = ToolCallPolicy.ASK_FOR_APPROVAL
    # Public host group ids by phase, as snapshotted at start: {"setup": (...), "work": (...)}.
    public_hosts: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


def _resolve_policy(session: CodeMinionsSession) -> ToolCallPolicy:
    """The stored policy, strictly; a null or unrecognised value asks for approval (the safe side)."""
    try:
        return ToolCallPolicy(session.tool_call_policy)
    except ValueError:
        logger.warning(f"CodeMinions session {session.id} has an unusable tool_call_policy; asking for approval")
        return ToolCallPolicy.ASK_FOR_APPROVAL


def _repository() -> CodeMinionsSessionRepository:
    return CodeMinionsSessionRepository()


@dataclass(frozen=True)
class CallerSnapshot:
    """The gateway's one read (``caller_snapshot_by_actor``): the caller, its owner and its phase's setting rows.

    ``user`` is the owner as ``load_user_by_id`` gives them (``user_lookup_from_rows``): the active users row with its
    memberships and no knowledge bases, else None. ``has_user_row`` says a users row exists, active or not.
    ``settings`` maps each phase setting id that has a row to that detached, fully loaded row, in stored order;
    credential values are never in the repr.
    """

    caller: SessionCaller
    binding_id: str
    user: User | None
    has_user_row: bool
    settings: Mapping[str, Settings]

    def __repr__(self) -> str:
        return (
            f"CallerSnapshot(caller={self.caller!r}, binding_id={self.binding_id!r}, "
            f"has_user={self.user is not None}, has_user_row={self.has_user_row}, setting_ids={tuple(self.settings)!r})"
        )


def _caller(session: CodeMinionsSession) -> SessionCaller:
    stored = session.setting_ids or {}
    hosts = session.public_hosts or {}
    return SessionCaller(
        session_id=session.id,
        user_id=session.user_id,
        project=session.project,
        phase=SessionPhase(session.phase),
        setting_ids={phase: tuple(stored.get(phase) or ()) for phase in _PHASES},
        revoked=bool(session.revoked),
        state=SessionState(session.state),
        turn_id=session.current_turn_id,
        tool_call_policy=_resolve_policy(session),
        public_hosts={phase: tuple(hosts.get(phase) or ()) for phase in _PHASES},
    )


async def caller_by_actor(actor_name: str, actor_uid: str) -> SessionCaller | None:
    """The caller of the actor ``actor_name`` with uid ``actor_uid``, or ``None`` unless that binding is its session's
    current one (see the module docstring and ``CodeMinionsSessionRepository.current_binding_by_actor``)."""
    found = await asyncio.to_thread(_repository().current_binding_by_actor, actor_name, actor_uid)
    if found is None:
        return None
    _, session = found
    return _caller(session)


def _owner(rows: CallerRows) -> User | None:
    """The owner by the rule of ``load_user_by_id``, on the rows read (knowledge bases empty)."""
    return user_lookup_from_rows(rows.user, rows.has_user_row, rows.memberships).user


def snapshot_from_rows(rows: CallerRows) -> CallerSnapshot:
    """``CallerSnapshot`` from the repository's one read."""
    return CallerSnapshot(
        caller=_caller(rows.session),
        binding_id=rows.binding.id,
        user=_owner(rows),
        has_user_row=rows.has_user_row,
        settings={setting.id: setting for setting in rows.settings},
    )


async def caller_snapshot_by_actor(
    actor_name: str, actor_uid: str, *, executor: Executor | None = None
) -> CallerSnapshot | None:
    """The gateway's caller, owner and phase settings of the actor ``actor_name`` with uid ``actor_uid`` in one
    database read off the event loop (``CodeMinionsSessionRepository.current_caller_snapshot``), never cached; ``None``
    unless that binding is its session's current one. The read runs on ``executor`` when given, else on the loop's
    default one; either way the caller's context variables travel with it. ``caller_by_actor`` stays the LLM path's
    read."""
    read = _repository().current_caller_snapshot
    if executor is None:
        rows = await asyncio.to_thread(read, actor_name, actor_uid)
    else:
        bound = partial(contextvars.copy_context().run, read, actor_name, actor_uid)
        rows = await asyncio.get_running_loop().run_in_executor(executor, bound)
    return None if rows is None else snapshot_from_rows(rows)
