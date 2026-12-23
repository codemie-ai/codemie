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

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

import pytest
from sqlalchemy import insert, text
from sqlalchemy.engine import Connection, Engine
from sqlmodel import Session

from codemie.rest_api.models.share.shared_conversation import SharedConversation
from codemie_acs.models import acs_override_reason
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry.event_types import TRIGGER_EVENT_TYPES
from codemie_acs.vocabulary import ObjectType, OverrideEffect, PermissionClass
from tests.codemie_acs.acs_rows import add_override, add_permission, add_role, add_subject, write_type_rule
from tests.codemie_acs.evidence_rows import gap_rows
from tests.codemie_acs.history_rows import (
    COMMITTED,
    REFUSE_EVENT_WRITES,
    REQUIRED_CONTEXT,
    SCHEMA,
    START_SYNC,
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
from tests.codemie_acs.legacy_rows import (
    OWNER_ID,
    save_conversation,
    save_hosted_application,
    save_index,
    save_setting,
    save_skill,
    save_workflow,
)
from tests.codemie_acs.seed import seed

S = SCHEMA
ORIGIN = "history-origin"
ORIGIN_BEFORE_COMMIT = "reverse"
EPOCH = 4
SUBJECT_ID = "history-subject"
PERMISSION_CODE = "history:test"
ROLE_CODE = "history-role"
NEW_REASON_ID = "history-reason"
REVOKE_REASON_ID = "history-revoke-reason"
EARLIER_REVOCATION = datetime(2026, 1, 1, tzinfo=UTC)

CURRENT_XACT_ID = text("SELECT pg_current_xact_id()::text")
CLOCK = text("SELECT clock_timestamp()")
SET_ORIGIN = text("SELECT set_config('acs.origin', CAST(:value AS text), true)")
INSERT_SUBJECT = f"INSERT INTO {S}.acs_subject (id) VALUES ('{SUBJECT_ID}')"
INSERT_PROJECT = f"INSERT INTO {S}.acs_project (project_key) OVERRIDING SYSTEM VALUE VALUES (900)"
INSERT_OVERRIDE = (
    f"INSERT INTO {S}.acs_override (id, subject_id, permission_code, effect, reason_id, grantor_id, granted_at) "
    f"VALUES ('history-override', '{SUBJECT_ID}', '{PERMISSION_CODE}', 'GRANT', '{NEW_REASON_ID}', "
    "'history-grantor', now())"
)
INSERT_SYNCED_MODE = (
    f"INSERT INTO {S}.acs_mode (mode, mode_started_at, epoch, sync_started_at) VALUES ('legacy', now(), 1, now())"
)
MODE = text(f"SELECT mode, sync_started_at FROM {S}.acs_mode")
OVERRIDE_ROWS = text(f"SELECT * FROM {S}.acs_override ORDER BY id")
REVOKE_OVERRIDE = f"UPDATE {S}.acs_override SET revoked_at = now() WHERE id = "
OVERRIDE_CREATE_REFUSED = "created with acs.reason"
OVERRIDE_REVOKE_REFUSED = "revoked without acs.reason"
ACS_TABLES = text(
    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = :s AND c.relkind IN ('r', 'p') AND c.relname LIKE 'acs\\_%' ORDER BY c.relname"
)


@dataclass(frozen=True)
class Change:
    event_types: tuple[str, ...]
    table: str
    row_key: str
    statement: str
    reason: str | None = None


def _changes(table: str, row_key: str, *steps: tuple[str, str]) -> list[Change]:
    return [Change((event_type,), table, row_key, statement) for event_type, statement in steps]


MODE_CHANGES = [
    *_changes("acs_mode", "[]", ("mode.changed", f"UPDATE {S}.acs_mode SET native_first = true")),
    Change(("mode.deleted", "mode.created"), "acs_mode", "[]", f"DELETE FROM {S}.acs_mode; {INSERT_SYNCED_MODE}"),
]
PERMISSION = partial(_changes, "acs_permission", "history:test")
TYPE_RULE = partial(_changes, "acs_type_rule", "ASSISTANT")
OPERATION = partial(_changes, "acs_operation", "history-operation")
SYSTEM_AUTHORITY = partial(_changes, "acs_system_authority", '["history-label", "history-operation"]')
ROLE = partial(_changes, "acs_role", "history-role")
ROLE_PERMISSION = partial(_changes, "acs_role_permission", '["history-role", "history:test", "REGISTRY"]')
MODE_AND_REGISTRY_CHANGES = [
    *MODE_CHANGES,
    *PERMISSION(
        (
            "permission.created",
            f'INSERT INTO {S}.acs_permission (code, "class", display_name) '
            "VALUES ('history:test', 'PLATFORM', 'History')",
        ),
        ("permission.changed", f"UPDATE {S}.acs_permission SET display_name = 'Renamed'"),
    ),
    *TYPE_RULE(
        ("type_rule.created", f"INSERT INTO {S}.acs_type_rule (type) VALUES ('ASSISTANT')"),
        ("type_rule.changed", f"UPDATE {S}.acs_type_rule SET use_implies_view = true"),
        ("type_rule.deleted", f"DELETE FROM {S}.acs_type_rule"),
    ),
    *OPERATION(
        (
            "operation.created",
            f"INSERT INTO {S}.acs_operation (id, name, permission_code) "
            "VALUES ('history-operation', 'history-operation', 'history:test')",
        ),
        ("operation.changed", f"UPDATE {S}.acs_operation SET verb = 'VIEW'"),
    ),
    *SYSTEM_AUTHORITY(
        (
            "system_authority.created",
            f"INSERT INTO {S}.acs_system_authority (label, operation_id) "
            "VALUES ('history-label', 'history-operation')",
        ),
        ("system_authority.changed", f"UPDATE {S}.acs_system_authority SET writer = 'TRANSLATOR'"),
        ("system_authority.deleted", f"DELETE FROM {S}.acs_system_authority"),
    ),
    *OPERATION(("operation.deleted", f"DELETE FROM {S}.acs_operation")),
    *ROLE(
        ("role.created", f"INSERT INTO {S}.acs_role (code, display_name) VALUES ('history-role', 'History')"),
        ("role.changed", f"UPDATE {S}.acs_role SET display_name = 'Renamed'"),
    ),
    *ROLE_PERMISSION(
        (
            "role_permission.created",
            f"INSERT INTO {S}.acs_role_permission (role_code, permission_code, source) "
            "VALUES ('history-role', 'history:test', 'REGISTRY')",
        ),
        ("role_permission.changed", f"UPDATE {S}.acs_role_permission SET writer = 'TRANSLATOR'"),
        ("role_permission.deleted", f"DELETE FROM {S}.acs_role_permission"),
    ),
    *ROLE(("role.deleted", f"DELETE FROM {S}.acs_role")),
    *PERMISSION(("permission.deleted", f"DELETE FROM {S}.acs_permission")),
]

PROJECT = partial(_changes, "acs_project", "900")
SUBJECT = partial(_changes, "acs_subject", "history-subject")
SUBJECT_AND_PROJECT_CHANGES = [
    *PROJECT(("project.created", INSERT_PROJECT)),
    *SUBJECT(("subject.created", INSERT_SUBJECT)),
    *_changes(
        "acs_member",
        '["history-subject", 900]',
        (
            "member.created",
            f"INSERT INTO {S}.acs_member (subject_id, project_key) VALUES ('history-subject', 900)",
        ),
        ("member.changed", f"UPDATE {S}.acs_member SET writer = 'TRANSLATOR'"),
        ("member.deleted", f"DELETE FROM {S}.acs_member"),
    ),
    *_changes(
        "acs_assignment",
        "history-assignment",
        (
            "assignment.created",
            f"INSERT INTO {S}.acs_assignment (id, subject_id, role_code, grantor_id, granted_at) "
            "VALUES ('history-assignment', 'history-subject', 'history-role', 'history-grantor', now())",
        ),
        ("assignment.changed", f"UPDATE {S}.acs_assignment SET grantor_id = 'history-other-grantor'"),
        ("assignment.deleted", f"DELETE FROM {S}.acs_assignment"),
    ),
    *PROJECT(
        ("project.ended", f"UPDATE {S}.acs_project SET ended_at = now()"),
        ("project.changed", f"UPDATE {S}.acs_project SET ended_at = now()"),
        ("project.deleted", f"DELETE FROM {S}.acs_project"),
    ),
    *SUBJECT(
        ("subject.changed", f"UPDATE {S}.acs_subject SET external = true"),
        ("subject.deactivated", f"UPDATE {S}.acs_subject SET active = false"),
        ("subject.activated", f"UPDATE {S}.acs_subject SET active = true"),
        ("subject.deleted", f"DELETE FROM {S}.acs_subject"),
    ),
]

OBJECT = partial(_changes, "acs_object", '["ASSISTANT", "history-object"]')
OVERRIDE = partial(Change, table="acs_override", row_key="history-override")
OBJECT_AND_OVERRIDE_CHANGES = [
    *OBJECT(
        (
            "object.created",
            f"INSERT INTO {S}.acs_object (type, id, project_key, owner_id) "
            "VALUES ('ASSISTANT', 'history-object', 900, 'history-owner')",
        ),
        ("object.owner_changed", f"UPDATE {S}.acs_object SET owner_id = 'history-new-owner'"),
        ("object.changed", f"UPDATE {S}.acs_object SET writer = 'TRANSLATOR'"),
    ),
    *_changes(
        "acs_grant",
        "history-grant",
        (
            "grant.created",
            f"INSERT INTO {S}.acs_grant (id, object_type, object_id, principal_kind, principal_id, grade) "
            "VALUES ('history-grant', 'ASSISTANT', 'history-object', 'USER', 'history-subject', 'VIEW')",
        ),
        ("grant.grade_changed", f"UPDATE {S}.acs_grant SET grade = 'EDIT'"),
        ("grant.changed", f"UPDATE {S}.acs_grant SET principal_id = 'history-other-subject'"),
        ("grant.revoked", f"DELETE FROM {S}.acs_grant"),
    ),
    *OBJECT(("object.deleted", f"DELETE FROM {S}.acs_object")),
    OVERRIDE(("override.created",), statement=INSERT_OVERRIDE, reason=NEW_REASON_ID),
    OVERRIDE(("override.changed",), statement=f"UPDATE {S}.acs_override SET expires_at = now() + interval '1 day'"),
    OVERRIDE(
        ("override.revoked",), statement=f"UPDATE {S}.acs_override SET revoked_at = now()", reason=REVOKE_REASON_ID
    ),
    OVERRIDE(("override.deleted",), statement=f"DELETE FROM {S}.acs_override"),
]


def _nothing(_engine: Engine) -> None:
    return None


def _assigned_role(engine: Engine) -> None:
    add_role(engine, ROLE_CODE, [])


def _override_parents(engine: Engine) -> None:
    add_subject(engine, SUBJECT_ID)
    add_permission(engine, PERMISSION_CODE, PermissionClass.PLATFORM)
    with engine.begin() as connection:
        connection.execute(insert(acs_override_reason).values(id=NEW_REASON_ID, reason="history reason"))


def _object_and_override_parents(engine: Engine) -> None:
    _override_parents(engine)
    with engine.begin() as connection:
        write_type_rule(connection, ObjectType.ASSISTANT)
        connection.execute(text(INSERT_PROJECT))


def _images(change: Change, before: dict | None, after: dict | None) -> list[tuple[dict | None, dict | None]]:
    if len(change.event_types) == 1:
        return [(before, after)]
    return [(before, None), (None, after)]


def _assert_commits_with_its_events(engine: Engine, change: Change) -> None:
    known = event_ids(engine)
    with engine.begin() as connection:
        set_context(connection, epoch=EPOCH, reason=change.reason)
        before = row_images(connection, change.table).get(change.row_key)
        connection.execute(SET_ORIGIN, {"value": ORIGIN_BEFORE_COMMIT})
        connection.execute(text(change.statement))
        connection.execute(SET_ORIGIN, {"value": ORIGIN})
        after = row_images(connection, change.table).get(change.row_key)
        xact_id = connection.execute(CURRENT_XACT_ID).scalar_one()
        clock_before_commit = connection.execute(CLOCK).scalar_one()

    written = new_events(engine, known)
    expected = [
        (event_type, change.table, change.row_key, previous, new)
        for event_type, (previous, new) in zip(change.event_types, _images(change, before, after), strict=True)
    ]
    assert [
        (event.event_type, event.table_name, event.row_key, event.previous_image, event.new_image) for event in written
    ] == expected, change.event_types
    for event in written:
        assert {name: getattr(event, name) for name in REQUIRED_CONTEXT} == REQUIRED_CONTEXT, change.event_types
        assert (event.origin, event.epoch, str(event.xact_id), event.detail, event.reason_id) == (
            ORIGIN,
            EPOCH,
            xact_id,
            None,
            change.reason,
        ), change.event_types
        assert event.occurred_at >= clock_before_commit, change.event_types


@pytest.mark.parametrize(
    ("add_parents", "changes"),
    [
        (_nothing, MODE_AND_REGISTRY_CHANGES),
        (_assigned_role, SUBJECT_AND_PROJECT_CHANGES),
        (_object_and_override_parents, OBJECT_AND_OVERRIDE_CHANGES),
    ],
    ids=["mode-and-registry", "subject-and-project", "object-and-override"],
)
def test_each_row_change_commits_with_one_event_of_its_type(
    sync_engine: Engine, add_parents: Callable[[Engine], None], changes: list[Change]
) -> None:
    add_parents(sync_engine)
    start_sync(sync_engine)

    for change in changes:
        _assert_commits_with_its_events(sync_engine, change)


def test_every_trigger_event_type_has_one_tested_change() -> None:
    changes = [*MODE_AND_REGISTRY_CHANGES, *SUBJECT_AND_PROJECT_CHANGES, *OBJECT_AND_OVERRIDE_CHANGES]

    assert sorted(event_type for change in changes for event_type in change.event_types) == sorted(TRIGGER_EVENT_TYPES)


def test_an_update_that_changes_no_column_writes_no_event(sync_engine: Engine) -> None:
    add_subject(sync_engine, SUBJECT_ID)
    start_sync(sync_engine)
    known = event_ids(sync_engine)

    with sync_engine.begin() as connection:
        set_context(connection)
        connection.execute(text(f"UPDATE {S}.acs_subject SET active = active, writer = writer"))
        connection.execute(text(f"UPDATE {S}.acs_subject SET external = true"))

    assert [event.event_type for event in new_events(sync_engine, known)] == ["subject.changed"]


def test_history_begins_with_the_sync_start_that_is_read_at_commit(sync_engine: Engine) -> None:
    with sync_engine.begin() as connection:
        connection.execute(text(INSERT_SUBJECT))
    assert (subject_ids(sync_engine), events(sync_engine), gap_rows(sync_engine)) == ([SUBJECT_ID], [], [])

    with sync_engine.begin() as connection:
        set_context(connection)
        connection.execute(text(INSERT_PROJECT))
        connection.execute(START_SYNC)
    project, mode = events(sync_engine)
    assert (project.event_type, project.table_name, project.row_key) == ("project.created", "acs_project", "900")
    assert (mode.event_type, mode.table_name, mode.row_key) == ("mode.changed", "acs_mode", "[]")
    assert mode.previous_image["sync_started_at"] is None
    assert mode.new_image["sync_started_at"] is not None


def _acs_row_counts(engine: Engine) -> dict[str, int]:
    with engine.connect() as connection:
        tables = connection.execute(ACS_TABLES, {"s": SCHEMA}).scalars().all()
        return {
            table: connection.execute(text(f"SELECT count(*) FROM {SCHEMA}.{table}")).scalar_one() for table in tables
        }


def _save_shared_conversation(engine: Engine, conversation_id: str) -> None:
    with Session(engine) as session:
        session.add(
            SharedConversation(
                id=str(uuid4()),
                share_id=str(uuid4()),
                conversation_id=conversation_id,
                shared_by_user_id=OWNER_ID,
                share_token="history-share-token",
            )
        )
        session.commit()


def test_legacy_writes_touch_no_acs_table(sync_engine: Engine) -> None:
    counts = _acs_row_counts(sync_engine)

    seed(sync_engine)
    save_workflow()
    save_skill()
    save_index()
    save_setting()
    save_hosted_application()
    _save_shared_conversation(sync_engine, save_conversation().id)

    with sync_engine.connect() as connection:
        mode = tuple(connection.execute(MODE).one())
    assert _acs_row_counts(sync_engine) == counts
    assert "acs_history_event" in counts
    assert mode == ("legacy", None)


def _insert_subject(connection: Connection, **settings: object) -> None:
    set_context(connection, **settings)
    connection.execute(text(INSERT_SUBJECT))


def _insert_subject_with_a_refused_event(connection: Connection) -> None:
    connection.execute(REFUSE_EVENT_WRITES)
    _insert_subject(connection)


def test_a_change_without_context_commits_with_a_gap_row_in_legacy_and_shadow(sync_engine: Engine) -> None:
    start_sync(sync_engine)

    for mode in (AcsMode.LEGACY, AcsMode.SHADOW):
        switch_mode(sync_engine, mode)
        for setting in REQUIRED_CONTEXT:
            known = event_ids(sync_engine)
            known_gaps = len(gap_rows(sync_engine))

            outcome = commit_outcome(sync_engine, partial(_insert_subject, **{setting: ""}))

            [gap] = gap_rows(sync_engine)[known_gaps:]
            assert (outcome, subject_ids(sync_engine)) == (COMMITTED, [SUBJECT_ID]), (mode, setting)
            assert (gap.rule, gap.row_table, gap.row_key, gap.subject_id, gap.window_ends_at) == (
                "GAP_RULE",
                "acs_subject",
                SUBJECT_ID,
                SUBJECT_ID,
                None,
            ), (mode, setting)
            assert new_events(sync_engine, known) == [], (mode, setting)
            with sync_engine.begin() as connection:
                set_context(connection)
                connection.execute(text(f"DELETE FROM {S}.acs_subject"))


def test_a_change_without_context_rolls_back_in_activating_and_enforce(sync_engine: Engine) -> None:
    start_sync(sync_engine)

    for mode in (AcsMode.ACTIVATING, AcsMode.ENFORCE):
        switch_mode(sync_engine, mode)
        known = event_ids(sync_engine)

        for setting in REQUIRED_CONTEXT:
            outcome = commit_outcome(sync_engine, partial(_insert_subject, **{setting: ""}))
            assert f"without acs.{setting}" in outcome, (mode, setting)

        assert (subject_ids(sync_engine), new_events(sync_engine, known), gap_rows(sync_engine)) == ([], [], []), mode


def test_a_change_with_a_refused_event_rolls_back_in_each_mode(sync_engine: Engine) -> None:
    start_sync(sync_engine)

    for mode in AcsMode:
        switch_mode(sync_engine, mode)
        known = event_ids(sync_engine)

        outcome = commit_outcome(sync_engine, _insert_subject_with_a_refused_event)

        assert "acs_history_event_refused" in outcome, mode
        assert (subject_ids(sync_engine), new_events(sync_engine, known), gap_rows(sync_engine)) == ([], [], []), mode


def _override_rows(engine: Engine) -> list[dict]:
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(OVERRIDE_ROWS).mappings()]


def _change_override(connection: Connection, statement: str, reason: str | None, **settings: object) -> None:
    set_context(connection, reason=reason, **settings)
    connection.execute(text(statement))


def test_an_override_change_without_its_reason_rolls_back_in_each_mode(sync_engine: Engine) -> None:
    _override_parents(sync_engine)
    live = add_override(sync_engine, SUBJECT_ID, PERMISSION_CODE, OverrideEffect.GRANT)
    revoked = add_override(
        sync_engine, SUBJECT_ID, PERMISSION_CODE, OverrideEffect.GRANT, revoked_at=EARLIER_REVOCATION
    )
    start_sync(sync_engine)
    rows = _override_rows(sync_engine)
    refused = {
        "created with no reason": (INSERT_OVERRIDE, None, OVERRIDE_CREATE_REFUSED),
        "created with another reason": (INSERT_OVERRIDE, "history-other-reason", OVERRIDE_CREATE_REFUSED),
        "revoked with no reason": (f"{REVOKE_OVERRIDE}'{live}'", None, OVERRIDE_REVOKE_REFUSED),
        "revoked again with no reason": (f"{REVOKE_OVERRIDE}'{revoked}'", None, OVERRIDE_REVOKE_REFUSED),
    }

    for mode in AcsMode:
        switch_mode(sync_engine, mode)
        known = event_ids(sync_engine)

        for name, (statement, reason, message) in refused.items():
            outcome = commit_outcome(sync_engine, partial(_change_override, statement=statement, reason=reason))
            assert message in outcome, (mode, name)

        assert (_override_rows(sync_engine), new_events(sync_engine, known)) == (rows, []), mode


def test_an_override_change_without_context_rolls_back_in_each_mode(sync_engine: Engine) -> None:
    _override_parents(sync_engine)
    start_sync(sync_engine)
    create_without_actor = partial(_change_override, statement=INSERT_OVERRIDE, reason=NEW_REASON_ID, actor_id="")

    for mode in AcsMode:
        switch_mode(sync_engine, mode)

        assert "without acs.actor_id" in commit_outcome(sync_engine, create_without_actor), mode
        assert (_override_rows(sync_engine), gap_rows(sync_engine)) == ([], []), mode
