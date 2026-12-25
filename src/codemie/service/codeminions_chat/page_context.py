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

"""The ``PageContext`` of one page of visible events, shared by the user events long poll and the conversation copy.

A page's frames depend on the turn and setup counts before its first ordinal, on its decided approval rows and on the
lowest stored ordinal of each tool call its gateway thoughts are tagged with; each is read with at most one query,
whatever the page's size, so every page of a turn that spans several scans gets its own correct context. A page with
no tag issues no tool-call query. The aliases of the settings its approval cards name are one more lookup; the request
previews ride on the approvals query and are read only when the caller opts in (the owner's events page).
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from codemie.repository.codeminions_turn_boundaries import ENDED_TURN_KINDS
from codemie.service.codeminions_chat.chat_projection import (
    SETUP_DONE,
    PageContext,
    TextSegments,
    ProjectedEvent,
    decided_approval_ids,
    needs_text_replay,
    open_step_after,
    page_ids,
    replay_text,
    requested_approvals,
    setup_gateway_candidates,
)
from codemie.service.codeminions.integration_names import integration_id, integration_name
from codemie.service.codeminions.sessions.user_kinds import BUDGET_EXCEEDED, redacted_preview

# How many visible events before a page are replayed to continue a run of text that started before it.
_TEXT_TAIL = 2000

if TYPE_CHECKING:
    from codemie.repository.codeminions_approval_repository import CodeMinionsApprovalRepository
    from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository


# the two repositories, the page and its three read options
def page_context(  # noqa: PLR0913
    events: CodeMinionsEventRepository,
    approvals: CodeMinionsApprovalRepository,
    session_id: str,
    first_ordinal: int,
    page: Sequence[ProjectedEvent],
    *,
    aliases: Callable[[Collection[str]], Mapping[str, str | None]],
    with_previews: bool = False,
    repositories: Callable[[], Sequence[tuple[str, str]]] = tuple,
    entry_starts: Sequence[int] = (),
) -> PageContext:
    """The context of ``page``, whose first event has ordinal ``first_ordinal``; ``entry_starts`` are the session's
    history entry starts (``entry_extents``), where the main agent's text resets. ``with_previews`` (the owner's
    events page only) also reads the stored request preview of each requested and decided approval, in the same
    one approvals query; the setting aliases are one more lookup.
    ``refusal_open`` (a gateway budget refusal is open
    before the page, so the page starts inside its hidden window) is one more bounded query. ``repositories`` (the
    session's configured ``(name, url)`` list) is called only when the page may hold a setup-time gateway record.
    A page that may continue a run of text, or end a turn, also replays the visible events before it
    (``visible_tail``, one bounded query) so its text thought ids and the turn's answer do not depend on where the
    page starts."""
    counts = events.count_kinds_before(session_id, first_ordinal, (*ENDED_TURN_KINDS, SETUP_DONE))
    ctx = build_context(
        events,
        approvals,
        session_id,
        page,
        turn=sum(counts[kind] for kind in ENDED_TURN_KINDS),
        setups=counts[SETUP_DONE],
        refusal_open=events.gateway_refusal_in_turn(session_id, BUDGET_EXCEEDED, before_ordinal=first_ordinal),
        aliases=aliases,
        with_previews=with_previews,
        repositories=repositories,
        entry_starts=entry_starts,
    )
    if setup_gateway_candidates(page, counts[SETUP_DONE]):
        # a record may belong to the step the page begins inside
        latest = events.latest_setup_event(session_id, first_ordinal)
        ctx.open_step = open_step_after(*latest, counts[SETUP_DONE]) if latest is not None else None
    if needs_text_replay(page, entry_starts):
        replay_text([_Replayed(row) for row in events.visible_tail(session_id, first_ordinal, _TEXT_TAIL)], ctx.text)
    return ctx


# the repositories, the events and the counts the caller already holds
def build_context(  # noqa: PLR0913
    events: CodeMinionsEventRepository,
    approvals: CodeMinionsApprovalRepository,
    session_id: str,
    page: Sequence[ProjectedEvent],
    *,
    turn: int,
    setups: int,
    refusal_open: bool,
    aliases: Callable[[Collection[str]], Mapping[str, str | None]],
    with_previews: bool = False,
    repositories: Callable[[], Sequence[tuple[str, str]]] = tuple,
    entry_starts: Sequence[int] = (),
) -> PageContext:
    """The context of ``page`` (any run of visible events, a whole history page included) from the counts and the
    refusal state before it, which the caller read: one approvals query (none without a decided approval or, with
    previews, a requested one), one tool-call query (none without a tag) and one alias lookup (none without a named
    setting)."""
    decided = decided_approval_ids(page)
    requested = requested_approvals(page)
    wanted = list(dict.fromkeys(decided))
    if with_previews:
        wanted = list(dict.fromkeys([*wanted, *(approval_id for approval_id, _ in requested if approval_id)]))
    read = approvals.by_ids(session_id, wanted) if wanted else {}
    rows = {approval_id: read[approval_id] for approval_id in decided if approval_id in read}
    approval_tags = {
        approval_id: (row.ref("tool_call_id"), row.ref("requested_ordinal")) for approval_id, row in rows.items()
    }
    ids = page_ids(page, approval_tags)
    scopes = [scope for _, scope in requested] + [row.subject for row in rows.values() if isinstance(row.subject, dict)]
    return PageContext(
        turn=turn,
        setups=setups,
        approvals={approval_id: (row.action, row.subject) for approval_id, row in rows.items()},
        tool_calls=events.tool_call_ordinals(session_id, ids) if ids else {},
        approval_tags=approval_tags,
        integration_names=_names(scopes, aliases),
        previews=_previews(read) if with_previews else {},
        with_previews=with_previews,
        refusal_open=refusal_open,
        repositories=list(repositories()) if setup_gateway_candidates(page, setups) else [],
        text=TextSegments(entry_starts=tuple(sorted(entry_starts))),
    )


class _Replayed:
    """A stored row as the text replay reads it: ``seq`` is the ordinal (only agent text is read, never redacted)."""

    def __init__(self, row: Any) -> None:
        self.seq, self.kind, self.source, self.payload = row.ordinal, row.kind, row.source, row.payload


def configured_repositories(configuration: Any) -> list[tuple[str, str]]:
    """``(name, url)`` of each entry of a session's ``configuration.repositories`` with a non-empty string name and
    url; anything else is skipped."""
    entries = configuration.get("repositories") if isinstance(configuration, Mapping) else None
    found: list[tuple[str, str]] = []
    for entry in entries if isinstance(entries, list) else []:
        name = entry.get("name") if isinstance(entry, Mapping) else None
        url = entry.get("url") if isinstance(entry, Mapping) else None
        if isinstance(name, str) and name and isinstance(url, str) and url:
            found.append((name, url))
    return found


def _names(
    scopes: Sequence[Mapping[str, Any]], aliases: Callable[[Collection[str]], Mapping[str, str | None]]
) -> dict[str, str]:
    """Each setting id the scopes name -> its shown name, with one alias lookup (none when no scope names one)."""
    setting_ids = {setting_id for scope in scopes if (setting_id := integration_id(scope)) is not None}
    if not setting_ids:
        return {}
    found = aliases(sorted(setting_ids))
    names: dict[str, str] = {}
    for scope in scopes:
        setting_id = integration_id(scope)
        name = integration_name(scope, found)
        if setting_id is not None and name is not None:
            names[setting_id] = name
    return names


def _previews(rows: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The stored display-only request preview of each read approval row that has one, redacted at read (an older row
    may hold it raw); one too deep to redact is not shown."""
    previews: dict[str, dict[str, Any]] = {}
    for approval_id, row in rows.items():
        preview = getattr(row, "preview", None)
        if isinstance(preview, dict) and (masked := redacted_preview(preview)) is not None:
            previews[approval_id] = masked
    return previews
