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

"""One list of event kinds: the names in ``event_kinds``, the partial-index kinds in the model, the boundary, opener and
activity sets, and the kinds the vendored schema defines move together; a change to one without the others fails here."""

from __future__ import annotations

import json
import re

import pytest

from codemie.clients.codeminions_contract.contract import ROOT
from codemie.repository import codeminions_turn_boundaries as boundaries
from codemie.repository.codeminions_session_repository import ACTIVITY_KINDS, QUIET_KINDS
from codemie.rest_api.models import codeminions as model
from codemie.rest_api.models.codeminions import (
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
)
from codemie.service.codeminions import event_kinds
from codemie.service.codeminions.sessions.user_kinds import VISIBLE_KINDS
from codemie.service.codeminions_chat.codeminion_turn_materializer import MARKER_KINDS

# Kinds only the backend writes; the vendored schema does not define them.
BACKEND_ONLY = {
    event_kinds.USER_MESSAGE,
    event_kinds.USER_ANSWER,
    event_kinds.SESSION_STATUS,
    event_kinds.LLM_REFUSED,
    event_kinds.QUOTA_WARNING,
    event_kinds.BACKGROUND_EVENT_IGNORED,
}


def _named_kinds() -> list[str]:
    return [value for name, value in vars(event_kinds).items() if name.isupper() and isinstance(value, str)]


def _sql_kinds(sql: str) -> set[str]:
    return set(re.findall(r"'([^']+)'", sql))


def _schema_kinds() -> set[str]:
    index = json.loads((ROOT / "index.json").read_text())
    path = ROOT / "schemas" / f"v{index['current']}" / "e3-events.schema.json"
    return set(json.loads(path.read_text())["$defs"])


# The runtime inputs each paired input kind reaches the host as (``turn_boundaries`` module docstring): a user message
# as the first task (``session.agent``) or a follow-up (``session.message``), a decided approval as its note.
_RUNTIME_INPUTS = {
    event_kinds.USER_MESSAGE: {"session.agent", "session.message"},
    event_kinds.APPROVAL_DECIDED: {"session.approval"},
}


def _published_input_kinds() -> list[str]:
    return json.loads((ROOT / "index.json").read_text())["host"]["turn_input_kinds"]


def test_the_paired_input_kinds_map_onto_the_published_turn_input_kinds():
    """AC10 (AR-3): the inputs the pairing pairs are the inputs the pinned runtime gives a turn end."""
    published = _published_input_kinds()
    client_outbox = {kind for kind, spec in boundaries.OPENER_SPECS.items() if spec.origin == "client_outbox"}
    assert client_outbox == set(boundaries.PAIRED_INPUT_KINDS)
    mapped = set().union(*(_RUNTIME_INPUTS[kind] for kind in client_outbox))

    assert mapped == set(published)
    assert "session.answer" not in published


def test_the_pinned_runtime_defines_agent_state_and_it_is_named():
    first = (ROOT / "PIN").read_text().splitlines()[0]

    assert first == "commit 8eccb01eff15e9083c2694a4f07e498373a12cf5"
    assert event_kinds.AGENT_STATE == "agent.state"
    assert event_kinds.AGENT_STATE in _schema_kinds()


def test_background_event_kinds_and_visible_aligned():
    visible_background = {
        event_kinds.BACKGROUND_TASK_STARTED,
        event_kinds.BACKGROUND_TASK_EVENT,
        event_kinds.BACKGROUND_TASK_ENDED,
        event_kinds.BACKGROUND_TURN_STARTED,
        event_kinds.BACKGROUND_TURN_ENDED,
    }
    assert visible_background == {
        "background.task.started",
        "background.task.event",
        "background.task.ended",
        "background.turn.started",
        "background.turn.ended",
    }
    assert event_kinds.BACKGROUND_EVENT_IGNORED == "background.event.ignored"
    assert event_kinds.BACKGROUND_EVENT_IGNORED in BACKEND_ONLY

    assert visible_background <= VISIBLE_KINDS
    assert event_kinds.PROCESS_STARTED not in VISIBLE_KINDS
    assert event_kinds.PROCESS_ENDED not in VISIBLE_KINDS
    assert event_kinds.BACKGROUND_EVENT_IGNORED not in VISIBLE_KINDS

    index = json.loads((ROOT / "index.json").read_text())
    version_dir = ROOT / "schemas" / f"v{index['current']}"
    e3_defs = json.loads((version_dir / "e3-events.schema.json").read_text())["$defs"]
    e2_defs = json.loads((version_dir / "e2-messages.schema.json").read_text())["$defs"]

    assert visible_background <= set(e3_defs)
    assert event_kinds.BACKGROUND_EVENT_IGNORED not in e3_defs

    agent_state_props = e3_defs["agent.state"]["properties"]
    assert {
        "active_background_task_ids",
        "pending_delivery_ids",
        "background_turn_delivery_id",
        "active_background_tasks_overflow",
        "pending_deliveries_overflow",
    } <= set(agent_state_props)

    task_ended = e3_defs["background.task.ended"]
    assert "stop_reason" in task_ended["properties"]
    assert "stop_reason" not in task_ended.get("required", [])

    for turn_kind in ("background.turn.started", "background.turn.ended"):
        turn_def = e3_defs[turn_kind]
        assert "deliveries" in turn_def["required"]
        deliveries = turn_def["properties"]["deliveries"]
        assert deliveries["type"] == "array"
        assert {"delivery_id", "task_id", "task_kind", "event_id"} <= set(deliveries["items"]["properties"])

    for message_kind in ("session.checkpoint", "session.interrupt"):
        msg_def = e2_defs[message_kind]
        assert msg_def["properties"]["stop_background"]["type"] == "boolean"
        assert "stop_background" not in msg_def.get("required", [])
        assert msg_def["properties"]["stop_reason"]["type"] == "string"
        assert "stop_reason" not in msg_def.get("required", [])

    assert "limit_scope" in CodeMinionsSession.__table__.columns
    assert "background_hold" not in CodeMinionsChannelPosition.__table__.columns
    assert "background_overflow_at" in CodeMinionsChannelPosition.__table__.columns
    assert {"session_id", "generation", "task_id", "task_kind", "status", "pending_delivery_id"} <= set(
        CodeMinionsBackgroundTask.__table__.columns.keys()
    )

    [bg_idx] = [
        i for i in CodeMinionsSessionEvent.__table__.indexes if i.name == "uq_codeminions_events_background_delivery"
    ]
    assert bg_idx.unique is True
    assert str(bg_idx.dialect_options["postgresql"]["where"]) == "kind = 'background.turn.started'"
    [bg_ev_idx] = [
        i for i in CodeMinionsSessionEvent.__table__.indexes if i.name == "ix_codeminions_events_background_task_event"
    ]
    assert str(bg_ev_idx.dialect_options["postgresql"]["where"]) == "kind = 'background.task.event'"


def test_the_workspace_event_kinds_the_adapter_parses_are_in_the_vendored_schema():
    from codemie.service.codeminions.channel import files_contract as fc

    adapter = {fc.EVENT_PUT, fc.EVENT_DELETED, fc.EVENT_CHANGED, fc.EVENT_SKIPPED, fc.EVENT_SNAPSHOT}
    assert adapter <= _schema_kinds()
    assert adapter <= set(fc._EVENT_PARSERS)


def test_the_reset_kinds_are_checked_against_the_hashed_vendored_schemas():
    """``session.reset.done`` is an E3 event and ``session.reset`` an E2 message: nothing vendored changes for them."""
    from codemie.service.codeminions.channel.outbox import RESET_KIND

    index = json.loads((ROOT / "index.json").read_text())
    messages = json.loads((ROOT / "schemas" / f"v{index['current']}" / "e2-messages.schema.json").read_text())

    assert event_kinds.RESET_DONE == "session.reset.done"
    assert event_kinds.RESET_DONE in _schema_kinds()
    assert RESET_KIND in messages["$defs"]


def _index_where(name: str) -> str:
    [index] = [i for i in CodeMinionsSessionEvent.__table__.indexes if i.name == name]
    return str(index.dialect_options["postgresql"]["where"])


def test_every_kind_name_holds_a_distinct_value():
    kinds = _named_kinds()
    assert kinds and len(kinds) == len(set(kinds))


def test_the_vendored_schema_defines_every_kind_but_the_backend_only_ones():
    named = set(_named_kinds())
    assert named - BACKEND_ONLY <= _schema_kinds()
    assert not BACKEND_ONLY & _schema_kinds()


@pytest.mark.parametrize(
    ("index_name", "sql", "expected"),
    [
        (model.SESSION_EVENT_TURN_KINDS_INDEX_NAME, model.SESSION_EVENT_TURN_KINDS_SQL, None),
        (
            model.SESSION_EVENT_OPENER_KINDS_INDEX_NAME,
            model.SESSION_EVENT_OPENER_KINDS_SQL,
            boundaries.OPENER_RULE_KINDS,
        ),
        (model.SESSION_EVENT_ACTIVITY_KINDS_INDEX_NAME, model.SESSION_EVENT_ACTIVITY_KINDS_SQL, ACTIVITY_KINDS),
    ],
)
def test_a_partial_index_is_declared_with_its_sql_and_names_known_kinds(index_name, sql, expected):
    assert _index_where(index_name) == sql
    assert _sql_kinds(sql) <= set(_named_kinds())
    if expected is not None:
        assert _sql_kinds(sql) >= set(expected)


def test_the_turn_kinds_index_covers_the_turn_boundaries_and_setup_done():
    expected = {*boundaries.TURN_BOUNDARY_KINDS, event_kinds.SETUP_DONE}
    assert _sql_kinds(model.SESSION_EVENT_TURN_KINDS_SQL) == expected


def test_the_activity_index_covers_exactly_its_kinds():
    assert _sql_kinds(model.SESSION_EVENT_ACTIVITY_KINDS_SQL) == set(ACTIVITY_KINDS)


def test_background_activity_and_quiet_kinds_aligned():
    bg_activity = {
        event_kinds.BACKGROUND_TASK_STARTED,
        event_kinds.BACKGROUND_TASK_EVENT,
        event_kinds.BACKGROUND_TASK_ENDED,
        event_kinds.BACKGROUND_TURN_STARTED,
        event_kinds.BACKGROUND_TURN_ENDED,
    }
    assert bg_activity <= set(ACTIVITY_KINDS)
    assert bg_activity <= _sql_kinds(model.SESSION_EVENT_ACTIVITY_KINDS_SQL)
    assert {event_kinds.BACKGROUND_TASK_ENDED, event_kinds.BACKGROUND_TURN_ENDED} <= set(QUIET_KINDS)
    assert not {
        event_kinds.BACKGROUND_TASK_STARTED,
        event_kinds.BACKGROUND_TASK_EVENT,
        event_kinds.BACKGROUND_TURN_STARTED,
    } & set(QUIET_KINDS)


def test_the_opener_and_boundary_sets_nest():
    paired = set(boundaries.PAIRED_INPUT_KINDS)
    host_openers = {kind for kind, spec in boundaries.OPENER_SPECS.items() if spec.origin == "host_event"}
    assert host_openers == {event_kinds.BACKGROUND_TURN_STARTED}
    assert paired <= set(boundaries.OPENER_RULE_KINDS)
    assert host_openers <= set(boundaries.OPENER_RULE_KINDS)
    assert host_openers <= set(boundaries.ENTRY_OPENING_KINDS)
    assert not (host_openers & paired)
    assert set(boundaries.ENTRY_OPENING_KINDS) - paired == {event_kinds.USER_ANSWER, *host_openers}
    assert boundaries.TURN_END in boundaries.OPENER_RULE_KINDS
    assert event_kinds.BACKGROUND_TURN_ENDED in boundaries.TURN_BOUNDARY_KINDS
    assert event_kinds.BACKGROUND_TURN_STARTED not in boundaries.TURN_BOUNDARY_KINDS
    assert set(boundaries.TURN_BOUNDARY_KINDS) <= set(boundaries.OPENER_RULE_KINDS)
    assert set(QUIET_KINDS) <= set(ACTIVITY_KINDS)
    assert set(boundaries.ENTRY_OPENING_KINDS) <= set(MARKER_KINDS)
    assert set(boundaries.TURN_BOUNDARY_KINDS) <= set(MARKER_KINDS)
    assert event_kinds.BACKGROUND_TURN_ENDED in _sql_kinds(model.SESSION_EVENT_TURN_KINDS_SQL)
    assert event_kinds.BACKGROUND_TURN_STARTED not in _sql_kinds(model.SESSION_EVENT_TURN_KINDS_SQL)
    assert {event_kinds.BACKGROUND_TURN_STARTED, event_kinds.BACKGROUND_TURN_ENDED} <= _sql_kinds(
        model.SESSION_EVENT_OPENER_KINDS_SQL
    )


def test_every_set_names_only_known_kinds():
    named = set(_named_kinds())
    for kinds in (
        boundaries.ENTRY_OPENING_KINDS,
        boundaries.PAIRED_INPUT_KINDS,
        boundaries.OPENER_RULE_KINDS,
        boundaries.TURN_BOUNDARY_KINDS,
        ACTIVITY_KINDS,
        QUIET_KINDS,
        MARKER_KINDS,
    ):
        assert set(kinds) <= named
