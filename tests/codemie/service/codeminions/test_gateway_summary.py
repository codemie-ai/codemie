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

"""``gateway.summary`` counting rules (pure): the host of an audited url, a request counted once, the background call
rule, the open background commands per generation, and routing feeding the writer."""

from __future__ import annotations

import pytest

from codemie.repository.integration_gateway_audit_repository import DecisionCount
from codemie.service.codeminions.gateway_summary import (
    HostSummary,
    host_of,
    is_background_call,
    open_parents,
    tally,
    terminal_tool_call,
)


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://API.Example.com/x?a=***", "api.example.com"),
        ("https://h.example:443/x", "h.example"),
        ("http://h.example:80/x", "h.example"),
        ("https://h.example:8443/x", "h.example:8443"),
        ("http://[::1]:8080/x", "[::1]:8080"),
        (None, None),
        ("", None),
        ("not a url", None),
    ],
)
def test_host_is_lower_case_with_the_default_port_dropped(url, host):
    assert host_of(url) == host


def _row(decision, *, tag="t1", url="https://h.example/x", gated=False, credentialed=False, count=1):
    return DecisionCount(tag, url, decision, gated, credentialed, count)


def test_every_decision_counts_once_the_fast_lane_included():
    counts = tally(
        [
            _row("allow", count=3),  # the fast lane: a public host, one strict allow row each
            _row("release", credentialed=True, count=2),  # a credential released
            _row("allow", gated=True, count=1),  # a gated write's allow, followed by its release
            _row("release", credentialed=True, count=1),
            _row("deny", count=4),
            _row("approval_required", gated=True, count=1),
            _row("deny", url=None),  # refused before its address was read: no host
            _row("allow", tag=None, url="https://other.example/y"),
        ]
    )

    assert counts == {("t1", "h.example"): [6, 5], (None, "other.example"): [1, 0]}


def test_summary_payload_has_requests_as_allowed_plus_denied():
    assert HostSummary("t1", "h.example", 3, 2).payload() == {
        "parent_id": "t1",
        "host": "h.example",
        "requests": 5,
        "allowed": 3,
        "denied": 2,
    }


@pytest.mark.parametrize(
    ("update", "background"),
    [
        ({"rawInput": {"command": "npm start", "run_in_background": True}}, True),
        (
            {"rawInput": {"command": "x", "run_in_background": True}, "_meta": {"claudeCode": {"toolName": "Bash"}}},
            True,
        ),
        (
            {"rawInput": {"command": "x", "run_in_background": True}, "_meta": {"claudeCode": {"toolName": "Task"}}},
            False,
        ),
        ({"rawInput": {"command": "x", "run_in_background": "true"}}, False),
        ({"rawInput": {"command": "x"}}, False),
        ({"rawInput": {}}, False),
        (None, False),
    ],
)
def test_background_call_rule_is_the_hosts(update, background):
    assert is_background_call(update) is background


@pytest.mark.parametrize(
    ("payload", "ended"),
    [
        (
            {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed"}},
            ("t1", "completed"),
        ),
        ({"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "failed"}}, ("t1", "failed")),
        ({"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "in_progress"}}, None),
        ({"update": {"sessionUpdate": "tool_call", "toolCallId": "t1", "status": "completed"}}, None),
        ({"update": {"sessionUpdate": "tool_call_update", "status": "completed"}}, None),
        ({}, None),
    ],
)
def test_only_a_completed_or_failed_tool_call_update_ends_a_call(payload, ended):
    assert terminal_tool_call(payload) == ended


def test_open_background_commands_are_tracked_per_generation():
    rows = [
        (1, "process.started", {"process_id": "a", "parent_id": "a"}),
        (1, "process.started", {"process_id": "b", "parent_id": "b"}),
        (1, "process.ended", {"process_id": "a", "parent_id": "a", "reason": "exited"}),
        (2, "process.ended", {"process_id": "b", "parent_id": "b", "reason": "exited"}),  # another generation's end
        (2, "process.started", {"process_id": "c", "parent_id": "c"}),
        (2, "process.ended", {"process_id": "c", "parent_id": "c", "reason": "stopped"}),
    ]

    assert open_parents(rows) == {"b"}


def test_gateway_summary_preserves_process_attribution():
    from codemie.service.codeminions.channel.routing import _SUMMARY_KINDS  # noqa: PLC0415
    from codemie.service.codeminions.event_kinds import PROCESS_ENDED, PROCESS_STARTED  # noqa: PLC0415
    from codemie.service.codeminions.sessions.user_kinds import VISIBLE_KINDS  # noqa: PLC0415
    from codemie.service.codeminions_chat.chat_projection import PageContext, project  # noqa: PLC0415
    from codemie.service.codeminions_chat.user_sessions import UserEvent  # noqa: PLC0415

    # process.ended stays wired into gateway.summary routing and process.started/ended into open_parents tracking
    assert PROCESS_ENDED in _SUMMARY_KINDS
    assert open_parents([(1, PROCESS_STARTED, {"process_id": "tc-1", "parent_id": "tc-1"})]) == {"tc-1"}

    # process.* is retired from user-visible chat projection
    assert PROCESS_STARTED not in VISIBLE_KINDS
    assert PROCESS_ENDED not in VISIBLE_KINDS
    ev = UserEvent.model_construct(
        seq=1,
        time="2026-12-23T00:00:00Z",
        kind=PROCESS_STARTED,
        source="host",
        payload={"process_id": "tc-1", "parent_id": "tc-1", "command": "npm start"},
    )
    assert project(ev, PageContext()) is None
