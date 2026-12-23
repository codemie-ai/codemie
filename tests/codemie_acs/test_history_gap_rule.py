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

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Row, text
from sqlalchemy.engine import Connection, Engine

from codemie_acs.service.mode import AcsMode
from tests.codemie_acs.acs_rows import add_role
from tests.codemie_acs.history_rows import (
    REFUSE_EVENT_WRITES,
    REQUIRED_CONTEXT,
    SCHEMA,
    SET_SETTING,
    commit_outcome,
    event_ids,
    events,
    new_events,
    row_images,
    set_context,
    start_sync,
    subject_ids,
    switch_mode,
)

S = SCHEMA
SUBJECT_ID = "gap-subject"
OTHER_SUBJECT_ID = "gap-other-subject"
ROLE_CODE = "gap-role"
GAP_RULE = "GAP_RULE"
REFUSE_GAP_ROWS = text(
    f"ALTER TABLE {S}.acs_evidence_gap ADD CONSTRAINT acs_evidence_gap_refused CHECK (false) NOT VALID"
)
GAP_ROWS = text(f"SELECT * FROM {S}.acs_evidence_gap ORDER BY alarm_at, id")
CURRENT_XACT_ID = text("SELECT pg_current_xact_id()::text")
CLOCK = text("SELECT clock_timestamp()")
WARNING_PREFIX = "WARNING:  "
INSERT_SUBJECT = text(f"INSERT INTO {S}.acs_subject (id) VALUES (:id)")


@dataclass(frozen=True)
class Change:
    event_type: str
    table: str
    row_key: str
    subject_id: str | None
    statement: str


FIRST_LOGIN = (
    Change(
        "subject.created",
        "acs_subject",
        "gap-subject",
        SUBJECT_ID,
        f"INSERT INTO {S}.acs_subject (id) VALUES ('gap-subject')",
    ),
    Change(
        "project.created",
        "acs_project",
        "900",
        None,
        f"INSERT INTO {S}.acs_project (project_key) OVERRIDING SYSTEM VALUE VALUES (900)",
    ),
    Change(
        "member.created",
        "acs_member",
        '["gap-subject", 900]',
        SUBJECT_ID,
        f"INSERT INTO {S}.acs_member (subject_id, project_key) VALUES ('gap-subject', 900)",
    ),
    Change(
        "assignment.created",
        "acs_assignment",
        "gap-assignment",
        SUBJECT_ID,
        f"INSERT INTO {S}.acs_assignment (id, subject_id, role_code, grantor_id, granted_at) "
        "VALUES ('gap-assignment', 'gap-subject', 'gap-role', 'gap-grantor', now())",
    ),
)
DEACTIVATION = Change(
    "subject.deactivated",
    "acs_subject",
    "gap-subject",
    SUBJECT_ID,
    f"UPDATE {S}.acs_subject SET active = false WHERE id = 'gap-subject'",
)
MEMBERSHIP_REMOVAL = Change(
    "member.deleted", "acs_member", '["gap-subject", 900]', SUBJECT_ID, f"DELETE FROM {S}.acs_member"
)


@dataclass(frozen=True)
class Committed:
    warnings: list[str]
    xact_id: str
    clock_before_commit: datetime


def _set_gap_rule(connection: Connection, value: str) -> None:
    connection.execute(SET_SETTING, {"name": "acs.gap_rule", "value": value})


def _gap_warnings(connection: Connection) -> list[str]:
    notices = connection.connection.driver_connection.notices
    return [notice.removeprefix(WARNING_PREFIX).rstrip("\n") for notice in notices if "acs_evidence_gap:" in notice]


def _commit_under_the_gap_rule(engine: Engine, changes: Iterable[Change], **context: object) -> Committed:
    with engine.connect() as connection:
        del connection.connection.driver_connection.notices[:]
        with connection.begin():
            set_context(connection, **context)
            _set_gap_rule(connection, "on")
            for change in changes:
                connection.execute(text(change.statement))
            _set_gap_rule(connection, "")
            xact_id = connection.execute(CURRENT_XACT_ID).scalar_one()
            clock_before_commit = connection.execute(CLOCK).scalar_one()
        warnings = _gap_warnings(connection)
    return Committed(warnings, xact_id, clock_before_commit)


def _gap_rows(engine: Engine) -> list[Row]:
    with engine.connect() as connection:
        return list(connection.execute(GAP_ROWS))


def _images(engine: Engine, table: str) -> dict[str, dict]:
    with engine.connect() as connection:
        return row_images(connection, table)


def _assert_commits_with_gap_rows(engine: Engine, changes: tuple[Change, ...], **context: object) -> None:
    step = [change.event_type for change in changes]
    known_events = event_ids(engine)
    known_gaps = {gap.id for gap in _gap_rows(engine)}

    committed = _commit_under_the_gap_rule(engine, changes, **context)

    gaps = [gap for gap in _gap_rows(engine) if gap.id not in known_gaps]
    assert [(gap.rule, gap.row_table, gap.row_key, gap.subject_id, gap.window_ends_at) for gap in gaps] == [
        (GAP_RULE, change.table, change.row_key, change.subject_id, None) for change in changes
    ], step
    assert all(gap.window_starts_at == gap.alarm_at >= committed.clock_before_commit for gap in gaps), step
    assert committed.warnings == [
        f"acs_evidence_gap: table={change.table}, key={change.row_key}, domain=acs" for change in changes
    ], step
    assert new_events(engine, known_events) == [], step


def test_an_event_error_under_the_gap_rule_commits_with_a_gap_row_after_the_sync_start(sync_engine: Engine) -> None:
    add_role(sync_engine, ROLE_CODE, [])
    [subject, *others] = FIRST_LOGIN
    early = Change("subject.created", "acs_subject", "early", "early", subject.statement.replace(SUBJECT_ID, "early"))
    no_actor = Change(
        "subject.created", "acs_subject", "other", "other", subject.statement.replace(SUBJECT_ID, "other")
    )

    before_the_sync = _commit_under_the_gap_rule(sync_engine, [early], actor_id=None)
    assert (before_the_sync.warnings, _gap_rows(sync_engine), events(sync_engine)) == ([], [], [])

    start_sync(sync_engine)
    _assert_commits_with_gap_rows(sync_engine, (no_actor,), actor_id=None)
    assert subject_ids(sync_engine) == ["early", "other"]

    with sync_engine.begin() as connection:
        connection.execute(REFUSE_EVENT_WRITES)
    _assert_commits_with_gap_rows(sync_engine, (subject, *others))
    for change in FIRST_LOGIN:
        assert change.row_key in _images(sync_engine, change.table), change.table

    _assert_commits_with_gap_rows(sync_engine, (DEACTIVATION,))
    assert _images(sync_engine, "acs_subject")[SUBJECT_ID]["active"] is False

    _assert_commits_with_gap_rows(sync_engine, (MEMBERSHIP_REMOVAL,))
    assert _images(sync_engine, "acs_member") == {}


def test_a_change_under_the_gap_rule_without_an_error_writes_one_event_and_no_gap_row(sync_engine: Engine) -> None:
    add_role(sync_engine, ROLE_CODE, [])
    start_sync(sync_engine)

    for change in (*FIRST_LOGIN, DEACTIVATION, MEMBERSHIP_REMOVAL):
        known = event_ids(sync_engine)
        before = _images(sync_engine, change.table).get(change.row_key)

        committed = _commit_under_the_gap_rule(sync_engine, [change])

        after = _images(sync_engine, change.table).get(change.row_key)
        written = new_events(sync_engine, known)
        assert [
            (
                event.event_type,
                event.table_name,
                event.row_key,
                event.previous_image,
                event.new_image,
                event.xact_id,
            )
            for event in written
        ] == [
            (
                change.event_type,
                change.table,
                change.row_key,
                before,
                after,
                committed.xact_id,
            )
        ], change.event_type
        assert {name: getattr(written[0], name) for name in REQUIRED_CONTEXT} == REQUIRED_CONTEXT, change.event_type
        assert (committed.warnings, _gap_rows(sync_engine)) == ([], []), change.event_type


def _second_row_after_the_setting_was_emptied(connection: Connection) -> None:
    set_context(connection)
    connection.execute(REFUSE_EVENT_WRITES)
    _set_gap_rule(connection, "on")
    connection.execute(INSERT_SUBJECT, {"id": SUBJECT_ID})
    _set_gap_rule(connection, "")
    connection.execute(INSERT_SUBJECT, {"id": OTHER_SUBJECT_ID})


def _failed_gap_write(connection: Connection) -> None:
    set_context(connection)
    connection.execute(REFUSE_EVENT_WRITES)
    connection.execute(REFUSE_GAP_ROWS)
    _set_gap_rule(connection, "on")
    connection.execute(INSERT_SUBJECT, {"id": SUBJECT_ID})


def test_no_permitted_gap_or_a_failed_gap_write_rolls_back_in_each_mode(sync_engine: Engine) -> None:
    start_sync(sync_engine)

    for mode in AcsMode:
        switch_mode(sync_engine, mode)
        known = event_ids(sync_engine)

        no_permitted_gap = commit_outcome(sync_engine, _second_row_after_the_setting_was_emptied)
        failed_gap_write = commit_outcome(sync_engine, _failed_gap_write)

        assert "acs_history_event_refused" in no_permitted_gap, mode
        assert "acs_evidence_gap_refused" in failed_gap_write, mode
        assert (subject_ids(sync_engine), new_events(sync_engine, known), _gap_rows(sync_engine)) == ([], [], []), mode
