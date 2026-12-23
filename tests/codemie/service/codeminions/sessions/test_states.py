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

from __future__ import annotations

import importlib
import inspect
from dataclasses import fields

import pytest

from codemie.rest_api.models.codeminions import SessionState as State
from codemie.service.codeminions.channel.outbox import CONTROL_KINDS
from codemie.service.codeminions.sessions.states import (
    ALLOWED,
    STEP_KINDS_BY_STATE,
    STEP_TRAITS,
    StepKindTraits,
    allowed,
)

S = State

EDGES = [
    (S.STARTING, S.WORK),
    (S.WORK, S.SUSPENDING),
    (S.SUSPENDING, S.SUSPENDED),
    (S.SUSPENDING, S.WORK),
    (S.SUSPENDED, S.RESUMING),
    (S.RESUMING, S.WORK),
    (S.STARTING, S.STOPPING),
    (S.WORK, S.STOPPING),
    (S.SUSPENDED, S.STOPPING),
    (S.STOPPING, S.STOPPED),
    (S.STOPPING, S.WORK),  # a limit stop whose checkpoint is busy is given up
    (S.WORK, S.RESUMING),
    (S.FAILED, S.RESUMING),
    (S.STOPPED, S.RESUMING),
]
NON_TERMINAL = [s for s in State if s not in (S.STOPPED, S.FAILED)]


@pytest.mark.parametrize(("src", "dst"), EDGES)
def test_spec_edges_are_allowed(src, dst):
    assert allowed(src, dst)


@pytest.mark.parametrize("src", NON_TERMINAL)
def test_any_non_terminal_state_may_fail(src):
    assert allowed(src, S.FAILED)


def test_suspend_failure_returns_to_work():
    assert allowed(S.SUSPENDING, S.WORK)


def test_stopping_returns_to_work_only_when_its_checkpoint_is_given_up():
    assert allowed(S.STOPPING, S.WORK)


def test_stopped_and_failed_cannot_restart():
    # Fork is out of S0 (AC6): nothing revives a stopped or failed session as a new start.
    assert not allowed(S.STOPPED, S.STARTING)
    assert not allowed(S.FAILED, S.STARTING)


@pytest.mark.parametrize("dst", [d for d in State if d != S.RESUMING])
def test_stopped_and_failed_only_exit_to_resuming(dst):
    assert not allowed(S.STOPPED, dst)
    assert not allowed(S.FAILED, dst)


def test_suspending_cannot_resume():
    assert not allowed(S.SUSPENDING, S.RESUMING)


def test_resuming_exits_are_work_and_failed():
    assert ALLOWED[S.RESUMING] == frozenset({S.WORK, S.FAILED})


def test_nothing_else_is_allowed():
    expected = set(EDGES) | {(s, S.FAILED) for s in NON_TERMINAL}
    actual = {(src, dst) for src in State for dst in State if allowed(src, dst)}
    assert actual == expected


def test_table_covers_every_state():
    assert set(ALLOWED) == set(State)


# --- the lifecycle step table (AC12): every trait has a named reader -------------------------------------------------

# Each ``StepKindTraits`` field and the function that reads it. A new trait without an entry here fails
# ``test_every_step_trait_has_a_named_reader``; a reader that stops reading its trait fails it too.
TRAIT_READERS = {
    "owns_snapshot": [("codemie.service.codeminions.sessions.snapshots", "SnapshotEngine._on_reply")],
    "clock_from_send": [("codemie.service.codeminions.channel.host_channel", "OutboxHostChannel._set_state")],
}
# The readers of ``STEP_KINDS_BY_STATE``: the begin guards and the poll rule.
KINDS_BY_STATE_READERS = [
    ("codemie.repository.codeminions_session_repository", "_states_for"),
    ("codemie.repository.codeminions_session_repository", "CodeMinionsSessionRepository.begin_snapshot"),
    ("codemie.service.codeminions.channel.poller", "poll_mode"),
]


def _source(module_name: str, qualname: str) -> str:
    target = importlib.import_module(module_name)
    for part in qualname.split("."):
        target = getattr(target, part)
    return inspect.getsource(target)


def test_every_step_trait_has_a_named_reader():
    assert {f.name for f in fields(StepKindTraits)} == set(TRAIT_READERS)
    for trait, readers in TRAIT_READERS.items():
        for module_name, qualname in readers:
            assert f".{trait}" in _source(module_name, qualname), (trait, qualname)


def test_step_kinds_by_state_is_read_by_the_begin_guards_and_the_poll_rule():
    for module_name, qualname in KINDS_BY_STATE_READERS:
        assert "STEP_KINDS_BY_STATE" in _source(module_name, qualname), qualname


def test_step_tables_cover_every_state_and_control_kind_and_no_step_ends_a_session():
    assert set(STEP_KINDS_BY_STATE) == set(State)
    assert set(STEP_TRAITS) == set(CONTROL_KINDS)
    assert STEP_KINDS_BY_STATE[S.STOPPED] == STEP_KINDS_BY_STATE[S.FAILED] == frozenset()
    assert set().union(*STEP_KINDS_BY_STATE.values()) == set(CONTROL_KINDS)
