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

"""The page-context helper shared by the events long poll and the conversation copier."""

from __future__ import annotations

import json
from types import SimpleNamespace

from tests.codemie.codeminions_approval_rows import approval_row
from codemie.configs import config
from codemie.service.codeminions_chat.chat_projection import SETUP_DONE, TURN_END, project_page
from codemie.service.codeminions.channel.outbox import reset_message_id
from codemie.service.codeminions_chat.page_context import page_context
from codemie.service.codeminions.sessions.user_kinds import BUDGET_EXCEEDED, REFUSAL_WINDOW_CLOSERS, VISIBLE_KINDS
from codemie.service.codeminions_chat.user_sessions import UserEvent, visible_page

_KINDS = [SETUP_DONE, "agent.update", TURN_END, "agent.update", "agent.update", TURN_END, "agent.update"]


class _Events:
    """Ordinals 1..7; the kinds count by ordinal exactly like the repository query."""

    def __init__(self) -> None:
        self.asked: list[int] = []
        self.tool_calls_asked: list[list[str]] = []
        self.latest_setup: tuple[str, dict] | None = None
        self.setup_asked: list[int] = []

    def latest_setup_event(self, session_id: str, before_ordinal: int):
        self.setup_asked.append(before_ordinal)
        return self.latest_setup

    def count_kinds_before(self, session_id: str, before_ordinal: int, kinds: tuple[str, ...]) -> dict[str, int]:
        self.asked.append(before_ordinal)
        seen = _KINDS[: before_ordinal - 1]
        return {kind: seen.count(kind) for kind in kinds}

    def gateway_refusal_in_turn(self, session_id, reason, before_ordinal=None, since=None, *, db=None) -> bool:
        return False

    def tool_call_ordinals(self, session_id: str, tool_call_ids: list[str]) -> dict[str, int]:
        self.tool_calls_asked.append(sorted(tool_call_ids))
        return {"tc-1": 1} if "tc-1" in tool_call_ids else {}


class _Approvals:
    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, object]:
        self.asked.append(approval_ids)
        return {
            i: approval_row(kind="shell", scope={"cmd": "ls"}, tool_call_id="tc-2", requested_ordinal=1)
            for i in approval_ids
        }


def _no_aliases(setting_ids):
    return {}


class _Aliases:
    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    def __call__(self, setting_ids):
        self.asked.append(sorted(setting_ids))
        return {"set-a": "Jira", "set-b": None}


class _PreviewApprovals:
    """Rows for every asked id: ``ap-req`` is requested on the page, ``ap-dec`` decided."""

    def __init__(self) -> None:
        self.asked: list[list[str]] = []

    def by_ids(self, session_id: str, approval_ids: list[str]) -> dict[str, object]:
        self.asked.append(sorted(approval_ids))
        rows = {
            "ap-req": approval_row(
                kind="http_write",
                scope={"integration": "set-a"},
                tool_call_id=None,
                requested_ordinal=1,
                request_preview={"method": "POST"},
            ),
            "ap-dec": approval_row(
                kind="http_write",
                scope={"integration": "set-b"},
                tool_call_id=None,
                requested_ordinal=1,
                request_preview={"method": "PUT"},
            ),
        }
        return {i: rows[i] for i in approval_ids if i in rows}


def _event(seq: int, kind: str = "agent.update", source: str = "agent", payload: dict | None = None):
    return SimpleNamespace(seq=seq, kind=kind, source=source, payload=payload or {})


def test_page_context_counts_per_page_for_a_turn_spanning_pages():
    events, approvals = _Events(), _Approvals()

    first = page_context(events, approvals, "s-1", 1, [_event(1), _event(2)], aliases=_no_aliases)
    second = page_context(events, approvals, "s-1", 3, [_event(3), _event(4)], aliases=_no_aliases)
    third = page_context(events, approvals, "s-1", 5, [_event(5), _event(6)], aliases=_no_aliases)

    assert (first.setups, first.turn) == (0, 0)
    assert (second.setups, second.turn) == (1, 0)
    assert (third.setups, third.turn) == (1, 1)
    assert approvals.asked == []


def test_page_context_reads_decided_approvals_of_the_page():
    decided = _event(2, "approval.decided", "gateway", {"approval_id": "ap-1"})
    approvals = _Approvals()

    ctx = page_context(_Events(), approvals, "s-1", 1, [_event(1), decided], aliases=_no_aliases)

    assert ctx.approvals == {"ap-1": ("shell", {"cmd": "ls"})}
    assert ctx.approval_tags == {"ap-1": ("tc-2", 1)}
    assert approvals.asked == [["ap-1"]]


def test_one_query_only_when_ids():
    events = _Events()
    untagged = [_event(1), _event(2, "gateway.decision", "gateway", {"decision": "allow"})]
    tagged = [
        _event(3, "gateway.decision", "gateway", {"decision": "allow", "tool_call_id": "tc-1"}),
        _event(4, "approval.decided", "gateway", {"approval_id": "ap-1"}),
        _event(5, "gateway.decision", "agent", {"tool_call_id": "tc-agent"}),
    ]

    empty = page_context(events, _Approvals(), "s-1", 1, untagged, aliases=_no_aliases)
    assert events.tool_calls_asked == []
    assert empty.tool_calls == {}

    ctx = page_context(events, _Approvals(), "s-1", 3, tagged, aliases=_no_aliases)
    assert events.tool_calls_asked == [["tc-1", "tc-2"]]
    assert ctx.tool_calls == {"tc-1": 1}


class _Repositories:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return [("app", "https://github.com/org/app")]


def test_repositories_are_read_only_for_a_possible_setup_time_record():
    record = _event(2, "gateway.decision", "gateway", {"phase": "setup", "url": "https://github.com/org/app/x"})
    work = _event(2, "gateway.decision", "gateway", {"phase": "work", "url": "https://github.com/org/app/x"})
    phase_less = _event(4, "gateway.decision", "gateway", {"url": "https://github.com/org/app/x"})

    loader = _Repositories()
    none = page_context(_Events(), _Approvals(), "s-1", 1, [_event(1), work], aliases=_no_aliases, repositories=loader)
    later = page_context(_Events(), _Approvals(), "s-1", 3, [phase_less], aliases=_no_aliases, repositories=loader)
    assert loader.calls == 0
    assert none.repositories == [] and later.repositories == []

    ctx = page_context(_Events(), _Approvals(), "s-1", 1, [_event(1), record], aliases=_no_aliases, repositories=loader)
    assert loader.calls == 1
    assert ctx.repositories == [("app", "https://github.com/org/app")]


def test_the_step_a_page_begins_inside_is_read_only_for_a_possible_setup_time_record():
    record = _event(5, "gateway.decision", "gateway", {"phase": "setup", "url": "https://github.com/obra/x.git/a"})
    started = {"phase": "plugins", "state": "started", "name": "superpowers"}

    inside = _Events()
    inside.latest_setup = ("setup.phase", started)
    ctx = page_context(inside, _Approvals(), "s-1", 5, [record], aliases=_no_aliases)
    after_done = _Events()
    after_done.latest_setup = ("setup.phase", {**started, "state": "done"})
    closed = page_context(after_done, _Approvals(), "s-1", 5, [record], aliases=_no_aliases)
    plain = _Events()
    skipped = page_context(plain, _Approvals(), "s-1", 5, [_event(5)], aliases=_no_aliases)

    assert ctx.setups == 1 and ctx.open_step == "setup:1:plugins:superpowers" and inside.setup_asked == [5]
    assert closed.open_step is None
    assert skipped.open_step is None and plain.setup_asked == []


def _preview_page():
    return [
        _event(1, "approval.requested", "gateway", {"approval_id": "ap-req", "scope": {"integration": "set-a"}}),
        _event(2, "approval.decided", "gateway", {"approval_id": "ap-dec", "decision": "approved"}),
        _event(3, "approval.requested", "agent", {"approval_id": "ap-forged", "scope": {"integration": "set-x"}}),
    ]


def test_page_context_previews_opt_in():
    approvals, aliases = _PreviewApprovals(), _Aliases()

    ctx = page_context(_Events(), approvals, "s-1", 1, _preview_page(), aliases=aliases, with_previews=True)

    assert approvals.asked == [["ap-dec", "ap-req"]]
    assert set(ctx.approvals) == set(ctx.approval_tags) == {"ap-dec"}
    assert ctx.previews == {"ap-req": {"method": "POST"}, "ap-dec": {"method": "PUT"}}
    assert aliases.asked == [["set-a", "set-b"]]
    assert ctx.integration_names == {"set-a": "Jira", "set-b": "set-b"}

    plain = page_context(_Events(), _PreviewApprovals(), "s-1", 1, _preview_page(), aliases=_Aliases())

    assert plain.previews == {}
    assert plain.integration_names == {"set-a": "Jira", "set-b": "set-b"}
    assert (ctx.with_previews, plain.with_previews) == (True, False)


def test_page_context_masks_a_stored_card_preview_holding_a_raw_token():
    approvals = _PreviewApprovals()
    token = "glpat-" + "x" * 20
    raw = {"method": "POST", "body": f'{{"token": "{token}"}}'}
    approvals.by_ids = lambda session_id, ids: {
        "ap-req": approval_row(kind="http_write", scope={}, tool_call_id=None, requested_ordinal=1, request_preview=raw)
    }

    ctx = page_context(_Events(), approvals, "s-1", 1, _preview_page(), aliases=_no_aliases, with_previews=True)

    assert ctx.previews == {"ap-req": {"method": "POST", "body": '{"token": "***"}'}}
    assert token in raw["body"]  # the stored row is left as it was


# --- S1-11: the refusal window across pages and the blanked live payload ---------------------------------------------

_REFUSED = {"reason": "budget_exceeded", "scope": "project", "model": "gpt-x"}
_RAW_429 = "API Error 429 ExceededBudget Spend=1 Budget=1"


def _stored(ordinal: int, kind: str, source: str = "agent", payload: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        ordinal=ordinal, time="2026-11-25T00:00:00Z", kind=kind, source=source, payload=payload or {}
    )


def _chunk(ordinal: int, text: str) -> SimpleNamespace:
    update = {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}
    return _stored(ordinal, "agent.update", payload={"update": update})


class _Stored:
    """Stored visible rows; ``gateway_refusal_in_turn`` follows the repository query."""

    def __init__(self, rows: list[SimpleNamespace]) -> None:
        self.rows = rows
        self.refusal_asked: list[tuple[str, int | None]] = []
        self.tail_asked: list[int] = []

    def count_kinds_before(self, session_id, before_ordinal, kinds):
        seen = [row.kind for row in self.rows if row.ordinal < before_ordinal]
        return {kind: seen.count(kind) for kind in kinds}

    def tool_call_ordinals(self, session_id, tool_call_ids):
        return {}

    def gateway_refusal_in_turn(self, session_id, reason, before_ordinal=None, since=None, *, db=None):
        self.refusal_asked.append((reason, before_ordinal))
        below = [row for row in self.rows if before_ordinal is None or row.ordinal < before_ordinal]
        start = max((row.ordinal for row in below if row.kind in REFUSAL_WINDOW_CLOSERS), default=0)
        return any(
            row.ordinal > start
            and row.kind == "llm.refused"
            and row.source == "gateway"
            and row.payload.get("reason") == reason
            for row in below
        )

    def scan_visible(self, session_id, after, limit, scan_max):
        page = [row for row in self.rows if row.ordinal > after][:limit]
        return page, page[-1].ordinal if page else after

    def visible_tail(self, session_id, before_ordinal, limit):
        self.tail_asked.append(before_ordinal)
        return [row for row in self.rows if row.ordinal < before_ordinal and row.kind in VISIBLE_KINDS][-limit:]


def _turn_rows() -> list[SimpleNamespace]:
    return [
        _stored(1, "user.message", "user", {"text": "go"}),
        _chunk(2, "before"),
        _stored(3, "llm.refused", "gateway", _REFUSED),
        _chunk(4, _RAW_429),
        _stored(5, "llm.refused", "gateway", _REFUSED),
        _stored(6, TURN_END, payload={"stopReason": "error"}),
    ]


def _as_events(rows) -> list[UserEvent]:
    return [
        UserEvent(seq=row.ordinal, time=row.time, kind=row.kind, source=row.source, payload=row.payload) for row in rows
    ]


def _project(repo: _Stored, events: list[UserEvent], size: int):
    frames: list = []
    for start in range(0, len(events), size):
        page = events[start : start + size]
        ctx = page_context(repo, _Approvals(), "s-1", page[0].seq, page, aliases=_no_aliases)
        frames.extend(project_page(page, ctx))
    return frames


def _signature(result) -> list:
    return [None if frames is None else [f.model_dump(mode="json") for f in frames] for frames in result]


def test_turn_split_across_pages_matches_one_page():
    repo = _Stored(_turn_rows())
    events = _as_events(repo.rows)

    whole = _signature(_project(repo, events, 6))
    for size in (1, 2, 3, 4):
        assert _signature(_project(repo, events, size)) == whole

    assert whole[3] is None and whole[4] is None  # the 429 text and the second refusal are hidden
    assert whole[2][0]["generated_chunk"] == config.LITELLM_MSG_BUDGET_EXCEEDED
    assert (BUDGET_EXCEEDED, 5) in repo.refusal_asked


def test_page_after_a_closer_is_not_in_the_window():
    rows = [*_turn_rows(), _chunk(7, "next turn")]
    repo = _Stored(rows)

    ctx = page_context(repo, _Approvals(), "s-1", 7, _as_events(rows[6:]), aliases=_no_aliases)

    assert ctx.refusal_open is False


def test_hidden_events_payload_blanked():
    repo = _Stored(_turn_rows())
    stored_payloads = [dict(row.payload) for row in repo.rows]

    events, cursor = visible_page(
        repo,
        _Approvals(),
        "s-1",
        0,
        100,
        aliases=_no_aliases,
        with_previews=True,
        repositories=lambda: [],
    )

    assert cursor == 6
    by_seq = {event.seq: event for event in events}
    assert by_seq[4].payload == {} and by_seq[5].payload == {}
    assert by_seq[2].payload == repo.rows[1].payload
    assert by_seq[3].payload == _REFUSED
    assert by_seq[6].payload == {"stopReason": "error"}
    assert "Spend=" not in json.dumps([event.model_dump(mode="json") for event in events])
    assert [dict(row.payload) for row in repo.rows] == stored_payloads  # the stored rows keep the original payload
    assert repo.rows[3].payload["update"]["content"]["text"] == _RAW_429


def test_a_refusal_naming_a_reset_message_is_not_visible_but_one_naming_an_input_is():
    """AC5: a refused ``session.reset`` (deferred or live) neither ends a turn's stream nor renders; the backend's own
    failure of a held input does."""
    failed = {"message_id": "m-1", "reason": "x"}
    rows = [
        _stored(1, "user.message", "user", {"text": "go"}),
        _stored(2, "message.refused", "gateway", {"message_id": reset_message_id(), "error": {"code": "busy"}}),
        _stored(3, "message.refused", "platform", failed),
        _stored(4, "message.refused", "gateway", {"message_id": reset_message_id("x/retry"), "error": {"code": "x"}}),
    ]

    events, _ = visible_page(
        _Stored(rows), _Approvals(), "s-1", 0, 100, aliases=_no_aliases, with_previews=False, repositories=lambda: []
    )

    assert [(event.seq, event.kind) for event in events] == [(1, "user.message"), (3, "message.refused")]


# --- text runs: a page that starts inside a run continues it and its turn's answer ---------------------------------


def _text_turn_rows() -> list[SimpleNamespace]:
    tool = {"update": {"sessionUpdate": "tool_call", "toolCallId": "tc-1", "title": "Read"}}
    return [
        _stored(1, "user.message", "user", {"text": "go"}),
        _chunk(2, "Let me "),
        _chunk(3, "look."),
        _stored(4, "agent.update", payload=tool),
        _chunk(5, "Found "),
        _chunk(6, "it."),
        _stored(7, TURN_END, payload={"stopReason": "end_turn"}),
    ]


def test_text_run_split_across_pages_matches_one_page():
    repo = _Stored(_text_turn_rows())
    events = _as_events(repo.rows)

    whole = _signature(_project(repo, events, 7))
    for size in (1, 2, 3, 5):
        assert _signature(_project(repo, events, size)) == whole

    ids = [frames[0]["thought"]["id"] for frames in whole[1:6]]
    assert ids == ["agent:text:2", "agent:text:2", "agent:tc-1", "agent:text:5", "agent:text:5"]
    assert whole[6][-1]["generated"] == "Found it."


def test_the_text_tail_is_read_only_when_the_page_may_continue_a_run_or_end_a_turn():
    rows = _text_turn_rows()
    repo = _Stored(rows)
    events = _as_events(rows)

    page_context(repo, _Approvals(), "s-1", 1, events, aliases=_no_aliases, entry_starts=(1,))  # an entry start
    page_context(repo, _Approvals(), "s-1", 4, events[3:4], aliases=_no_aliases)  # a tool call only
    page_context(repo, _Approvals(), "s-1", 3, events[2:], aliases=_no_aliases)  # a chunk: may continue a run
    page_context(repo, _Approvals(), "s-1", 7, events[6:], aliases=_no_aliases)  # a turn end: carries the answer

    assert repo.tail_asked == [3, 7]
