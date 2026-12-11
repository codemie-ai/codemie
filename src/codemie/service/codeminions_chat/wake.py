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

"""The CodeMinions history pair hand-off of the feed wake's commit hook.

The hub, the commit hook and the cross-process relay are neutral (``service/live_wake``). This module observes the same
commits: the session ids among a commit's wake keys (``session:<id>``, marked by an event insert) go to the
post-commit history pair writer's schedule on its loop, with the turn boundaries the commit inserted.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from sqlalchemy.orm import Session

from codemie.configs.logger import logger
from codemie.repository.codeminions_event_repository import take_turn_ends
from codemie.service.feed_wake import session_ids
from codemie.service.live_wake import hub as live_hub

# The post-commit history pair writer's schedule (``history_pairs.PairScheduler``) and the loop it runs on.
_pairs: Callable[..., None] | None = None
_pairs_loop: asyncio.AbstractEventLoop | None = None


def install_pairs(schedule: Callable[..., None], loop: asyncio.AbstractEventLoop) -> None:
    """Make ``schedule`` (run on ``loop``) receive the session ids of every commit that stored events, and as a second
    argument the turn boundaries (``Boundary`` lists by session id) of a commit that inserted any."""
    global _pairs, _pairs_loop
    _pairs, _pairs_loop = schedule, loop


def uninstall_pairs(schedule: Callable[..., None] | None = None) -> None:
    """Clear the installed schedule; with ``schedule`` only when it is the installed one."""
    global _pairs, _pairs_loop
    if schedule is not None and _pairs is not schedule:
        return
    _pairs, _pairs_loop = None, None


def _on_commit(session: Session, keys: set[str]) -> None:
    """Hand the session ids among ``keys`` to the pair writer's schedule with the commit's turn boundaries; the
    boundaries are taken on every commit. No database work here, and never raises into a commit."""
    try:
        ends = take_turn_ends(session)
    except Exception as exc:
        logger.warning(f"CodeMinions history pair hook failed: {type(exc).__name__}")
        return
    ids = session_ids(keys)
    if not ids:
        return
    try:
        pairs, pairs_loop = _pairs, _pairs_loop
        if pairs is not None and pairs_loop is not None:
            args = (ids, ends) if ends else (ids,)
            pairs_loop.call_soon_threadsafe(pairs, *args)
    except Exception as exc:  # a missed pair is re-added by the reconcile repair
        logger.warning(f"CodeMinions history pair hook failed: {type(exc).__name__}")


def _on_rollback(session: Session) -> None:
    try:
        take_turn_ends(session)
    except Exception as exc:
        logger.warning(f"CodeMinions history pair hook failed: {type(exc).__name__}")


live_hub.observe(_on_commit, _on_rollback)
