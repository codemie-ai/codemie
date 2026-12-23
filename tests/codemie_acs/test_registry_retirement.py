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

import logging
import threading
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest
from sqlalchemy import Row, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError

from codemie_acs.repository import relation
from codemie_acs.repository.locks import AcsLockKey
from codemie_acs.service.errors import AcsError, RegistryInvalidError
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry import deny_copy
from codemie_acs.service.registry.entries import (
    OperationEntry,
    PermissionEntry,
    Registry,
    RetirementEntry,
    RoleEntry,
    RolePermissionEntry,
)
from codemie_acs.service.registry.sync import sync
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.service.system_context import system_context
from codemie_acs.vocabulary import ObjectType, OperationVerb, OverrideEffect, PermissionClass, SubjectType
from tests.codemie_acs.acs_rows import add_assignment, add_override, add_subject, override_reason_id
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.history_rows import events, set_context, start_sync
from tests.codemie_acs.registry_locks import (
    HOLD_REGISTRY_LOCK,
    HOLD_SHARED_FENCE,
    LOCK_WAIT_SECONDS,
    TRY_REGISTRY_LOCK,
    waiting_exclusive_locks,
)

OLD_CODE = "p:old"
NEW_CODE = "p:new"
SECOND_OLD_CODE = "p:second-old"
SECOND_NEW_CODE = "p:second-new"
ROLE_CODE = "holder"
SUBJECT_ID = "retirement-subject"
SOURCE_REASON = "reason of p:old"
EXPIRY = datetime(2099, 1, 1, tzinfo=UTC)
OTHER_EXPIRY = datetime(2098, 1, 1, tzinfo=UTC)
PAST = datetime(2020, 1, 1, tzinfo=UTC)
OLD = PermissionEntry(OLD_CODE, PermissionClass.OBJECT, "Old")
NEW = PermissionEntry(NEW_CODE, PermissionClass.OBJECT, "New")
SECOND_OLD = PermissionEntry(SECOND_OLD_CODE, PermissionClass.OBJECT, "Second old")
SECOND_NEW = PermissionEntry(SECOND_NEW_CODE, PermissionClass.OBJECT, "Second new")
HOLDER = RoleEntry(ROLE_CODE, "Holder")

BEFORE = Registry(
    revision=2,
    permissions=(OLD,),
    roles=(HOLDER,),
    role_permissions=(RolePermissionEntry(ROLE_CODE, OLD_CODE),),
    resources=("p",),
)
AFTER = Registry(
    revision=3,
    permissions=(NEW,),
    roles=(HOLDER,),
    role_permissions=(RolePermissionEntry(ROLE_CODE, NEW_CODE),),
    resources=("p",),
    retirements=(RetirementEntry(OLD_CODE, NEW_CODE),),
)
BEFORE_WITH_SUCCESSOR = replace(BEFORE, permissions=(OLD, NEW))
KEPT = PermissionEntry("p:kept", PermissionClass.OBJECT, "Kept")
ASSISTANT_RULE = next(entry for entry in TYPE_RULES if entry.type is ObjectType.ASSISTANT)
READ = OperationEntry("read", OLD_CODE, ObjectType.ASSISTANT, OperationVerb.VIEW)
BEFORE_WITH_OPERATION = replace(
    BEFORE,
    permissions=(OLD, KEPT),
    type_rules=(ASSISTANT_RULE,),
    operations=(READ,),
    resources=("p", "assistant"),
)
AFTER_WITH_OPERATION = replace(
    AFTER,
    permissions=(NEW, replace(KEPT, display_name="Renamed")),
    type_rules=(ASSISTANT_RULE,),
    operations=(replace(READ, permission_code=NEW_CODE),),
    resources=("p", "assistant"),
)

PERMISSIONS = text("SELECT code, retired_at IS NOT NULL, successor_code FROM acs_permission ORDER BY code")
DISPLAY_NAMES = text("SELECT code, display_name FROM acs_permission ORDER BY code")
OPERATIONS = text("SELECT name, permission_code FROM acs_operation ORDER BY name")
ROLE_PERMISSIONS = text(
    "SELECT role_code, permission_code FROM acs_role_permission ORDER BY role_code, permission_code"
)
OVERRIDES = text(
    "SELECT id, subject_id, permission_code, effect::text, expires_at, revoked_at, reason_id, grantor_id, "
    "granted_at, xmin::text FROM acs_override ORDER BY id"
)
REASONS = text("SELECT id, reason, xmin::text FROM acs_override_reason ORDER BY id")
COPIES = text(
    "SELECT o.subject_id, o.effect::text, o.expires_at, o.revoked_at, o.grantor_id, o.writer::text, r.reason "
    "FROM acs_override o JOIN acs_override_reason r ON r.id = o.reason_id "
    "WHERE o.permission_code = 'p:new' AND o.grantor_id = 'registry-sync' ORDER BY o.subject_id"
)
COPY_REASON_IDS = text("SELECT reason_id FROM acs_override WHERE grantor_id = 'registry-sync' ORDER BY reason_id")
COPY_IDS = text("SELECT id, reason_id FROM acs_override WHERE grantor_id = 'registry-sync'")
COPIED_CODES = text(
    "SELECT subject_id, permission_code FROM acs_override WHERE grantor_id = 'registry-sync' ORDER BY subject_id"
)
RETIRED_AT = text("SELECT retired_at FROM acs_permission WHERE code = 'p:old'")
REVISION = text("SELECT revision FROM acs_registry_revision")
REACH_REVISION = text("UPDATE acs_registry_revision SET revision = 3")
INSERT_UNKNOWN_PERMISSION = text(
    "INSERT INTO acs_permission (code, class, display_name) VALUES ('p:unknown', 'OBJECT', 'Unknown')"
)
DELETE_MODE = text("DELETE FROM acs_mode")
TURN_INTO_DENY = text("UPDATE acs_override SET effect = 'DENY' WHERE id = :id")
ACTIVATE = text("UPDATE acs_mode SET mode = 'activating'")
REVOKE = text("UPDATE acs_override SET revoked_at = now() WHERE id = :id")
REFUSE_SECOND_COPY = (
    text(
        "CREATE FUNCTION refuse_second_copy() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN IF EXISTS (SELECT FROM acs_override WHERE grantor_id = 'registry-sync') THEN "
        "RAISE EXCEPTION 'reason write refused'; END IF; RETURN NEW; END $$"
    ),
    text(
        "CREATE TRIGGER refuse_second_copy BEFORE INSERT ON acs_override_reason "
        "FOR EACH ROW EXECUTE FUNCTION refuse_second_copy()"
    ),
)
ALLOW_SECOND_COPY = text("DROP TRIGGER refuse_second_copy ON acs_override_reason")
RETIRE_BY_HAND = text("UPDATE acs_permission SET retired_at = now() WHERE code = 'p:old'")
KEPT_STATE = (
    text("SELECT code, retired_at, successor_code, xmin::text FROM acs_permission ORDER BY code"),
    text("SELECT role_code, permission_code, xmin::text FROM acs_role_permission ORDER BY role_code, permission_code"),
    text("SELECT revision, xmin::text FROM acs_registry_revision"),
)


def _rows(engine: Engine, statement: Any) -> list[tuple]:
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(statement)]


def _execute(engine: Engine, statement: Any) -> None:
    with engine.begin() as connection:
        connection.execute(statement)


def _revoke(engine: Engine, override_id: str, reason_id: str) -> None:
    with engine.begin() as connection:
        set_context(connection, reason=reason_id)
        connection.execute(REVOKE, {"id": override_id})


def _kept_state(engine: Engine) -> list[list[tuple]]:
    return [_rows(engine, statement) for statement in KEPT_STATE]


def test_an_unreadable_mode_and_a_disagreement_with_the_database_stop_the_sync_before_any_write(sync_engine):
    sync(BEFORE)
    before = _kept_state(sync_engine)
    _execute(sync_engine, DELETE_MODE)

    with pytest.raises(AcsError):
        sync(AFTER)

    assert _kept_state(sync_engine) == before

    _execute(sync_engine, RETIRE_BY_HAND)
    _execute(sync_engine, INSERT_UNKNOWN_PERMISSION)
    changed_by_hand = _kept_state(sync_engine)

    with pytest.raises(RegistryInvalidError) as error:
        sync(replace(BEFORE, revision=3))

    assert error.value.problems == (
        "it lists the permission 'p:old', which is retired in the database",
        "it neither lists nor retires the permission 'p:unknown', which is active in the database",
    )
    assert _kept_state(sync_engine) == changed_by_hand


def _held_codes(engine: Engine, subject_id: str) -> set[str]:
    binds = {**relation.subject_binds(subject_id, SubjectType.USER), relation.TIME_PARAM: datetime.now(UTC)}
    with engine.connect() as connection:
        return {row["permission_code"] for row in connection.execute(relation.held_rows(), binds).mappings()}


def _enter_mode(engine: Engine, mode: AcsMode = AcsMode.ENFORCE, release: Registry = BEFORE) -> None:
    sync(release)
    set_mode(engine, mode)
    add_subject(engine, SUBJECT_ID)


def test_a_retirement_in_legacy_mode_copies_nothing_and_warns_of_the_denies_it_drops(sync_engine, captured_logs):
    _enter_mode(sync_engine, AcsMode.LEGACY)
    add_override(sync_engine, SUBJECT_ID, OLD_CODE, OverrideEffect.DENY)
    add_assignment(sync_engine, SUBJECT_ID, ROLE_CODE)
    overrides = _rows(sync_engine, OVERRIDES)
    reasons = _rows(sync_engine, REASONS)

    sync(AFTER)

    assert _rows(sync_engine, PERMISSIONS) == [(NEW_CODE, False, None), (OLD_CODE, True, NEW_CODE)]
    assert _rows(sync_engine, ROLE_PERMISSIONS) == [(ROLE_CODE, NEW_CODE), (ROLE_CODE, OLD_CODE)]
    assert _rows(sync_engine, OVERRIDES) == overrides
    assert _rows(sync_engine, REASONS) == reasons
    assert _held_codes(sync_engine, SUBJECT_ID) == {NEW_CODE}
    assert [record.message for record in captured_logs if record.level == logging.WARNING] == [
        "acs_registry_denies_dropped: mode=legacy, codes=p:old, count=1, domain=acs"
    ]


def _copy_of(subject_id: str, expires_at: datetime | None = None) -> tuple:
    return (subject_id, "DENY", expires_at, None, "registry-sync", "WRITE_SERVICE", SOURCE_REASON)


def _created_events(engine: Engine) -> list[Row]:
    return [event for event in events(engine) if event.event_type == "override.created"]


def _created_reason_ids(engine: Engine) -> list[str]:
    return sorted(event.reason_id for event in _created_events(engine))


def _seed_source(engine: Engine) -> None:
    _enter_mode(engine)
    add_override(engine, SUBJECT_ID, OLD_CODE, OverrideEffect.DENY)
    start_sync(engine)


def _before_the_first_copy(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    write = deny_copy.run_native_write

    def wrapped(block, *, reason_id):
        monkeypatch.setattr(deny_copy, "run_native_write", write)
        change()
        return write(block, reason_id=reason_id)

    monkeypatch.setattr(deny_copy, "run_native_write", wrapped)


def test_a_retirement_copies_the_active_deny_to_the_successor_with_one_event_of_each_change(sync_engine):
    _enter_mode(sync_engine, AcsMode.ACTIVATING)
    source_id = add_override(sync_engine, SUBJECT_ID, OLD_CODE, OverrideEffect.DENY, expires_at=EXPIRY)
    start_sync(sync_engine)
    [source] = _rows(sync_engine, OVERRIDES)

    sync(AFTER)

    assert _rows(sync_engine, COPIES) == [_copy_of(SUBJECT_ID, EXPIRY)]
    [(reason_id,)] = _rows(sync_engine, COPY_REASON_IDS)
    assert reason_id != override_reason_id(source_id)
    [created] = _created_events(sync_engine)
    assert created.reason_id == reason_id
    assert (created.actor_id, created.subject_id, created.channel) == ("registry-sync", "registry-sync", "system")
    assert [
        event.new_image["writer"]
        for event in events(sync_engine)
        if event.event_type == "permission.changed" and event.row_key == OLD_CODE
    ] == ["REGISTRY_SYNC"]
    assert source in _rows(sync_engine, OVERRIDES)
    assert _rows(sync_engine, ROLE_PERMISSIONS) == [(ROLE_CODE, NEW_CODE), (ROLE_CODE, OLD_CODE)]
    assert _rows(sync_engine, PERMISSIONS) == [(NEW_CODE, False, None), (OLD_CODE, True, NEW_CODE)]


class CopyCase(NamedTuple):
    subject_id: str
    source: dict[str, object]
    successor: dict[str, object] | None = None
    code: str = OLD_CODE


DENY = {"effect": OverrideEffect.DENY}
DENY_TO_EXPIRY = {"effect": OverrideEffect.DENY, "expires_at": EXPIRY}
NOT_COPIED = (
    CopyCase("source-expired", {**DENY, "expires_at": PAST}),
    CopyCase("source-grant", {"effect": OverrideEffect.GRANT}),
    CopyCase("source-revoked", {**DENY, "revoked_at": PAST}),
    CopyCase("source-revoked-during-the-sync", DENY),
    CopyCase("successor-equal-date", DENY_TO_EXPIRY, DENY_TO_EXPIRY),
    CopyCase("successor-equal-empty", DENY, DENY),
)
COPIED = (
    CopyCase("deactivated", DENY),
    CopyCase("successor-grant", DENY_TO_EXPIRY, {"effect": OverrideEffect.GRANT, "expires_at": EXPIRY}),
    CopyCase("successor-other-date", DENY_TO_EXPIRY, {**DENY, "expires_at": OTHER_EXPIRY}),
    CopyCase("successor-revoked", DENY_TO_EXPIRY, {**DENY_TO_EXPIRY, "revoked_at": PAST}),
    CopyCase("two-equal-sources", DENY_TO_EXPIRY),
    CopyCase("two-equal-sources", DENY_TO_EXPIRY),
    CopyCase("two-retirements", DENY, code=SECOND_OLD_CODE),
)


def _seed_copy_cases(engine: Engine) -> dict[str, str]:
    cases = (*NOT_COPIED, *COPIED)
    for subject_id in sorted({case.subject_id for case in cases}):
        add_subject(engine, subject_id, active=subject_id != "deactivated")
    source_ids = {}
    for case in cases:
        source_ids[case.subject_id] = add_override(engine, case.subject_id, case.code, **case.source)
        if case.successor is not None:
            add_override(engine, case.subject_id, NEW_CODE, **case.successor)
    return source_ids


def test_a_retirement_copies_exactly_the_active_denies_the_successor_lacks(sync_engine, monkeypatch):
    _enter_mode(sync_engine, release=replace(BEFORE_WITH_SUCCESSOR, permissions=(OLD, NEW, SECOND_OLD)))
    revoked_id = _seed_copy_cases(sync_engine)["source-revoked-during-the-sync"]
    start_sync(sync_engine)
    before = [row for row in _rows(sync_engine, OVERRIDES) if row[0] != revoked_id]
    reason_count = len(_rows(sync_engine, REASONS))
    _before_the_first_copy(monkeypatch, lambda: _revoke(sync_engine, revoked_id, override_reason_id(revoked_id)))

    sync(
        replace(
            AFTER,
            permissions=(NEW, SECOND_NEW),
            retirements=(*AFTER.retirements, RetirementEntry(SECOND_OLD_CODE, SECOND_NEW_CODE)),
        )
    )

    assert _rows(sync_engine, COPIES) == [
        _copy_of("deactivated"),
        _copy_of("successor-grant", EXPIRY),
        _copy_of("successor-other-date", EXPIRY),
        _copy_of("successor-revoked", EXPIRY),
        _copy_of("two-equal-sources", EXPIRY),
    ]
    assert _rows(sync_engine, COPIED_CODES) == [
        ("deactivated", NEW_CODE),
        ("successor-grant", NEW_CODE),
        ("successor-other-date", NEW_CODE),
        ("successor-revoked", NEW_CODE),
        ("two-equal-sources", NEW_CODE),
        ("two-retirements", SECOND_NEW_CODE),
    ]
    assert len(_rows(sync_engine, REASONS)) == reason_count + 6
    assert _created_reason_ids(sync_engine) == [reason_id for (reason_id,) in _rows(sync_engine, COPY_REASON_IDS)]
    assert set(before) <= set(_rows(sync_engine, OVERRIDES))
    assert _rows(sync_engine, PERMISSIONS) == [
        (NEW_CODE, False, None),
        (OLD_CODE, True, NEW_CODE),
        (SECOND_NEW_CODE, False, None),
        (SECOND_OLD_CODE, True, SECOND_NEW_CODE),
    ]


def _add_late_deny(engine: Engine) -> None:
    add_subject(engine, "late")
    add_override(engine, "late", OLD_CODE, OverrideEffect.DENY)


def test_a_deny_committed_on_the_old_permission_while_the_copies_run_is_copied(sync_engine, monkeypatch):
    _enter_mode(sync_engine)
    add_override(sync_engine, SUBJECT_ID, OLD_CODE, OverrideEffect.DENY)
    _before_the_first_copy(monkeypatch, lambda: _add_late_deny(sync_engine))

    sync(AFTER)

    assert _rows(sync_engine, COPIES) == [_copy_of("late"), _copy_of(SUBJECT_ID)]
    assert (OLD_CODE, True, NEW_CODE) in _rows(sync_engine, PERMISSIONS)


@contextmanager
def _open_native_write_during_a_retirement(engine: Engine) -> Iterator[Connection]:
    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as writer:
            writer.execute(HOLD_SHARED_FENCE)
            retirement = pool.submit(sync, AFTER)
            assert waiting_exclusive_locks(engine, AcsLockKey.FENCE, 1) == 1
            yield writer
        retirement.result(timeout=LOCK_WAIT_SECONDS)


def test_a_retirement_waits_for_an_open_native_write_without_the_registry_lock_and_copies_its_deny(sync_engine):
    _enter_mode(sync_engine)
    source_id = add_override(sync_engine, SUBJECT_ID, OLD_CODE, OverrideEffect.GRANT)

    with _open_native_write_during_a_retirement(sync_engine) as writer:
        assert writer.execute(TRY_REGISTRY_LOCK).scalar_one()
        writer.execute(TURN_INTO_DENY, {"id": source_id})

    assert _rows(sync_engine, COPIES) == [_copy_of(SUBJECT_ID)]


def test_a_retirement_that_waited_for_the_activation_copies_the_denies(sync_engine):
    _enter_mode(sync_engine, AcsMode.LEGACY)
    add_override(sync_engine, SUBJECT_ID, OLD_CODE, OverrideEffect.DENY)

    with _open_native_write_during_a_retirement(sync_engine) as writer:
        writer.execute(ACTIVATE)

    assert _rows(sync_engine, COPIES) == [_copy_of(SUBJECT_ID)]


def _state(engine: Engine) -> tuple[object, ...]:
    return _kept_state(engine), _rows(engine, OVERRIDES), _rows(engine, REASONS), events(engine)


def test_a_second_sync_changes_nothing_and_a_later_release_does_not_copy_a_revoked_deny_again(sync_engine):
    _seed_source(sync_engine)
    sync(AFTER)
    retired = _state(sync_engine)

    sync(AFTER)

    assert _state(sync_engine) == retired

    [(copy_id, reason_id)] = _rows(sync_engine, COPY_IDS)
    _revoke(sync_engine, copy_id, reason_id)
    retired_at = _rows(sync_engine, RETIRED_AT)
    overrides = _rows(sync_engine, OVERRIDES)
    reasons = _rows(sync_engine, REASONS)

    sync(replace(AFTER, revision=4))

    assert _rows(sync_engine, OVERRIDES) == overrides
    assert _rows(sync_engine, REASONS) == reasons
    assert _rows(sync_engine, RETIRED_AT) == retired_at
    assert _rows(sync_engine, REVISION) == [(4,)]


def test_a_copy_and_the_last_step_do_nothing_when_another_pod_reached_the_revision(
    sync_engine, monkeypatch, captured_logs
):
    _seed_source(sync_engine)
    _before_the_first_copy(monkeypatch, lambda: _execute(sync_engine, REACH_REVISION))

    sync(AFTER)

    assert _rows(sync_engine, COPIES) == []
    assert _rows(sync_engine, PERMISSIONS) == [(NEW_CODE, False, None), (OLD_CODE, False, None)]
    assert "acs_registry_sync: revision=3, database_revision=3, written=false, domain=acs" in [
        record.message for record in captured_logs
    ]


def _insert_unknown_permission(engine: Engine) -> None:
    with engine.begin() as connection:
        set_context(connection)
        connection.execute(INSERT_UNKNOWN_PERMISSION)


def test_the_last_step_of_a_retirement_checks_the_database_again(sync_engine, monkeypatch):
    _seed_source(sync_engine)
    _before_the_first_copy(monkeypatch, lambda: _insert_unknown_permission(sync_engine))

    with pytest.raises(RegistryInvalidError, match="'p:unknown', which is active in the database"):
        sync(AFTER)

    assert _rows(sync_engine, REVISION) == [(2,)]
    assert (OLD_CODE, False, None) in _rows(sync_engine, PERMISSIONS)


def test_two_copies_at_the_same_time_wait_for_the_registry_lock_and_write_once(sync_engine):
    _enter_mode(sync_engine, release=BEFORE_WITH_SUCCESSOR)
    add_override(sync_engine, SUBJECT_ID, OLD_CODE, OverrideEffect.DENY)
    start_sync(sync_engine)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            with system_context("registry-sync"):
                deny_copy.copy_denies({OLD_CODE: NEW_CODE}, AFTER.revision)
        except BaseException as error:
            errors.append(error)

    copies = [threading.Thread(target=run, daemon=True) for _ in range(2)]
    with sync_engine.begin() as holder:
        holder.execute(HOLD_REGISTRY_LOCK)
        for thread in copies:
            thread.start()
        waiting = waiting_exclusive_locks(sync_engine, AcsLockKey.REGISTRY, 2)
    for thread in copies:
        thread.join(LOCK_WAIT_SECONDS)

    assert waiting == 2
    assert [thread.is_alive() for thread in copies] == [False, False]
    assert errors == []
    assert _rows(sync_engine, COPIES) == [_copy_of(SUBJECT_ID)]
    assert len(_created_reason_ids(sync_engine)) == 1


def test_a_failed_copy_retires_nothing_and_the_next_sync_copies_only_the_rest(sync_engine, captured_logs):
    _enter_mode(sync_engine, release=BEFORE_WITH_OPERATION)
    add_override(sync_engine, SUBJECT_ID, OLD_CODE, OverrideEffect.DENY)
    add_subject(sync_engine, "second")
    add_override(sync_engine, "second", OLD_CODE, OverrideEffect.DENY)
    start_sync(sync_engine)
    for statement in REFUSE_SECOND_COPY:
        _execute(sync_engine, statement)

    with pytest.raises(DBAPIError, match="reason write refused") as error:
        sync(AFTER_WITH_OPERATION)

    assert SOURCE_REASON not in "".join(traceback.format_exception(error.value))
    assert all(SOURCE_REASON not in record.message for record in captured_logs)
    assert _rows(sync_engine, PERMISSIONS) == [
        (KEPT.code, False, None),
        (NEW_CODE, False, None),
        (OLD_CODE, False, None),
    ]
    assert _rows(sync_engine, DISPLAY_NAMES) == [(KEPT.code, "Kept"), (NEW_CODE, "New"), (OLD_CODE, "Old")]
    assert _rows(sync_engine, OPERATIONS) == [("read", OLD_CODE)]
    assert _rows(sync_engine, ROLE_PERMISSIONS) == [(ROLE_CODE, OLD_CODE)]
    assert _rows(sync_engine, REVISION) == [(2,)]
    [first_copy] = _rows(sync_engine, COPY_IDS)

    _execute(sync_engine, ALLOW_SECOND_COPY)
    sync(AFTER_WITH_OPERATION)

    assert _rows(sync_engine, COPIES) == [_copy_of(SUBJECT_ID), _copy_of("second")]
    assert first_copy in _rows(sync_engine, COPY_IDS)
    assert _rows(sync_engine, PERMISSIONS) == [
        (KEPT.code, False, None),
        (NEW_CODE, False, None),
        (OLD_CODE, True, NEW_CODE),
    ]
    assert _rows(sync_engine, DISPLAY_NAMES) == [(KEPT.code, "Renamed"), (NEW_CODE, "New"), (OLD_CODE, "Old")]
    assert _rows(sync_engine, OPERATIONS) == [("read", NEW_CODE)]
    assert _rows(sync_engine, ROLE_PERMISSIONS) == [(ROLE_CODE, NEW_CODE), (ROLE_CODE, OLD_CODE)]
    assert _rows(sync_engine, REVISION) == [(3,)]
