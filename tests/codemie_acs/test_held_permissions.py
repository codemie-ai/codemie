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

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import pytest
from sqlalchemy import insert
from sqlalchemy.engine import Engine

from codemie_acs.models import acs_subject
from codemie_acs.repository import relation
from codemie_acs.service.registry.roles import ADMIN, PROJECT_ADMIN
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.vocabulary import ObjectType, OverrideEffect, PermissionClass, RolePermissionSource, SubjectType
from tests.codemie_acs.acs_rows import (
    GRANTED_AT,
    GRANTOR,
    add_assignment,
    add_lifetime,
    add_override,
    add_permission,
    add_project_name,
    add_role,
    end_lifetime,
    override_reason_id,
)

SUBJECT = "subject"
INACTIVE = "inactive"
TIME = datetime(2026, 6, 1, 12, tzinfo=UTC)
EARLIER = TIME - timedelta(days=1)
LATER = TIME + timedelta(days=1)

ALPHA = "alpha"
BETA = "beta"
GAMMA = "gamma"
UNKNOWN = "nowhere"

READ = "report:read"
WRITE = "report:write"
SETTINGS = "platform:settings"
OLD = "report:old"

READER = "reader"
WRITER = "writer"
SETTER = "setter"
RETIRED_ROLE = "retired-role"
TRANSLATED_ROLE = "translated-only"


class World(NamedTuple):
    engine: Engine
    alpha: int
    alpha_ended: int
    beta: int
    gamma_ended: int


class Held(NamedTuple):
    permission_code: str
    source_id: str
    scope_key: int | None
    grantor_id: str
    granted_at: datetime
    expires_at: datetime | None
    deny: bool
    reason_id: str | None
    denied: bool


def _ended_lifetime(engine: Engine, name: str) -> int:
    project_key = add_lifetime(engine, [])
    end_lifetime(engine, project_key)
    add_project_name(engine, project_key, name)
    return project_key


def _live_lifetime(engine: Engine, name: str) -> int:
    project_key = add_lifetime(engine, [])
    add_project_name(engine, project_key, name)
    return project_key


@pytest.fixture
def world(sync_engine) -> World:
    with sync_engine.begin() as connection:
        connection.execute(insert(acs_subject).values(id=SUBJECT, active=True))
        connection.execute(insert(acs_subject).values(id=INACTIVE, active=False))
    alpha_ended = _ended_lifetime(sync_engine, ALPHA)
    alpha = _live_lifetime(sync_engine, ALPHA)
    beta = _live_lifetime(sync_engine, BETA)
    gamma_ended = _ended_lifetime(sync_engine, GAMMA)
    add_permission(sync_engine, READ, PermissionClass.PROJECT)
    add_permission(sync_engine, WRITE, PermissionClass.PROJECT)
    add_permission(sync_engine, SETTINGS, PermissionClass.PLATFORM)
    add_permission(sync_engine, OLD, PermissionClass.PROJECT, retired=True)
    add_role(sync_engine, READER, [(READ, RolePermissionSource.REGISTRY)])
    add_role(sync_engine, WRITER, [(WRITE, RolePermissionSource.REGISTRY)])
    add_role(sync_engine, SETTER, [(SETTINGS, RolePermissionSource.REGISTRY)])
    add_role(sync_engine, RETIRED_ROLE, [(OLD, RolePermissionSource.REGISTRY)])
    return World(sync_engine, alpha, alpha_ended, beta, gamma_ended)


def _read(world: World, project_name: str | None = ALPHA, subject_id: str = SUBJECT) -> tuple[set[str], Counter]:
    binds = {
        **relation.subject_binds(subject_id, SubjectType.USER),
        relation.TIME_PARAM: TIME,
        relation.PROJECT_NAME_PARAM: project_name,
    }
    with world.engine.connect() as connection:
        effective = set(connection.execute(relation.effective_permissions(), binds).scalars())
        rows = connection.execute(relation.permission_provenance(), binds).mappings()
        provenance = Counter(Held(**{field: row[field] for field in Held._fields}) for row in rows)
    return effective, provenance


def _assigned(code: str, role: str, scope_key: int | None = None, *, denied: bool = False) -> Held:
    return Held(code, role, scope_key, GRANTOR, GRANTED_AT, None, False, None, denied)


def _overridden(
    code: str, override_id: str, *, deny: bool = False, denied: bool = False, expires_at: datetime | None = None
) -> Held:
    return Held(code, override_id, None, GRANTOR, GRANTED_AT, expires_at, deny, override_reason_id(override_id), denied)


def test_a_platform_scoped_assignment_counts_in_a_project_context(world):
    add_assignment(world.engine, SUBJECT, READER)

    assert _read(world) == ({READ}, Counter([_assigned(READ, READER)]))


def test_an_assignment_of_the_context_project_counts_with_its_scope(world):
    add_assignment(world.engine, SUBJECT, READER, world.alpha)

    assert _read(world) == ({READ}, Counter([_assigned(READ, READER, world.alpha)]))


def test_an_assignment_of_another_project_gives_nothing(world):
    add_assignment(world.engine, SUBJECT, READER, world.beta)

    assert _read(world) == (set(), Counter())


def test_an_assignment_of_an_ended_lifetime_of_the_context_name_gives_nothing(world):
    add_assignment(world.engine, SUBJECT, READER, world.alpha_ended)

    assert _read(world) == (set(), Counter())


def test_a_context_name_of_two_live_lifetimes_resolves_the_newest_one(world):
    newest = _live_lifetime(world.engine, ALPHA)
    add_assignment(world.engine, SUBJECT, READER, world.alpha)
    add_assignment(world.engine, SUBJECT, WRITER, newest)

    assert _read(world) == ({WRITE}, Counter([_assigned(WRITE, WRITER, newest)]))


def test_an_unknown_context_name_keeps_the_platform_assignments_and_the_overrides(world):
    add_assignment(world.engine, SUBJECT, READER)
    add_assignment(world.engine, SUBJECT, WRITER, world.alpha)
    override_id = add_override(world.engine, SUBJECT, SETTINGS, OverrideEffect.GRANT)

    expected = Counter([_assigned(READ, READER), _overridden(SETTINGS, override_id)])
    assert _read(world, UNKNOWN) == ({READ, SETTINGS}, expected)


def test_a_context_name_with_only_an_ended_lifetime_keeps_the_platform_assignments_and_the_overrides(world):
    add_assignment(world.engine, SUBJECT, READER)
    add_assignment(world.engine, SUBJECT, WRITER, world.gamma_ended)
    override_id = add_override(world.engine, SUBJECT, SETTINGS, OverrideEffect.GRANT)

    expected = Counter([_assigned(READ, READER), _overridden(SETTINGS, override_id)])
    assert _read(world, GAMMA) == ({READ, SETTINGS}, expected)


def test_the_platform_context_keeps_only_the_platform_assignments_and_the_overrides(world):
    add_assignment(world.engine, SUBJECT, READER)
    add_assignment(world.engine, SUBJECT, WRITER, world.alpha)
    override_id = add_override(world.engine, SUBJECT, SETTINGS, OverrideEffect.GRANT)

    expected = Counter([_assigned(READ, READER), _overridden(SETTINGS, override_id)])
    assert _read(world, None) == ({READ, SETTINGS}, expected)


def test_a_project_scoped_assignment_gives_no_platform_class_permission(world):
    add_assignment(world.engine, SUBJECT, SETTER, world.alpha)

    assert _read(world) == (set(), Counter())


def test_a_platform_scoped_assignment_gives_a_platform_class_permission(world):
    add_assignment(world.engine, SUBJECT, SETTER)

    assert _read(world) == ({SETTINGS}, Counter([_assigned(SETTINGS, SETTER)]))


def test_a_grant_override_counts_in_a_project_context(world):
    override_id = add_override(world.engine, SUBJECT, READ, OverrideEffect.GRANT)

    assert _read(world) == ({READ}, Counter([_overridden(READ, override_id)]))


def test_a_grant_override_counts_in_the_platform_context(world):
    override_id = add_override(world.engine, SUBJECT, READ, OverrideEffect.GRANT)

    assert _read(world, None) == ({READ}, Counter([_overridden(READ, override_id)]))


@pytest.mark.parametrize("project_name", [ALPHA, None], ids=["project-context", "platform-context"])
def test_a_deny_override_removes_an_assigned_permission_and_marks_every_row(world, project_name):
    add_assignment(world.engine, SUBJECT, READER, world.alpha)
    add_assignment(world.engine, SUBJECT, READER)
    deny_id = add_override(world.engine, SUBJECT, READ, OverrideEffect.DENY)

    expected = [
        _assigned(READ, READER, denied=True),
        _overridden(READ, deny_id, deny=True, denied=True),
    ]
    if project_name is not None:
        expected.append(_assigned(READ, READER, world.alpha, denied=True))
    assert _read(world, project_name) == (set(), Counter(expected))


def test_a_deny_override_removes_a_granted_permission_and_marks_both_rows(world):
    grant_id = add_override(world.engine, SUBJECT, READ, OverrideEffect.GRANT)
    deny_id = add_override(world.engine, SUBJECT, READ, OverrideEffect.DENY)

    expected = Counter([_overridden(READ, grant_id, denied=True), _overridden(READ, deny_id, deny=True, denied=True)])
    assert _read(world) == (set(), expected)


def test_a_deny_override_removes_only_its_own_permission(world):
    add_assignment(world.engine, SUBJECT, READER)
    add_assignment(world.engine, SUBJECT, WRITER)
    deny_id = add_override(world.engine, SUBJECT, READ, OverrideEffect.DENY)

    expected = Counter(
        [
            _assigned(READ, READER, denied=True),
            _assigned(WRITE, WRITER),
            _overridden(READ, deny_id, deny=True, denied=True),
        ]
    )
    assert _read(world) == ({WRITE}, expected)


def test_a_revoked_grant_gives_nothing(world):
    add_override(world.engine, SUBJECT, READ, OverrideEffect.GRANT, revoked_at=EARLIER)

    assert _read(world) == (set(), Counter())


def test_a_revoked_deny_removes_nothing(world):
    add_assignment(world.engine, SUBJECT, READER)
    add_override(world.engine, SUBJECT, READ, OverrideEffect.DENY, revoked_at=EARLIER)

    assert _read(world) == ({READ}, Counter([_assigned(READ, READER)]))


def test_an_expired_grant_gives_nothing(world):
    add_override(world.engine, SUBJECT, READ, OverrideEffect.GRANT, expires_at=EARLIER)

    assert _read(world) == (set(), Counter())


def test_an_expired_deny_removes_nothing(world):
    add_assignment(world.engine, SUBJECT, READER)
    add_override(world.engine, SUBJECT, READ, OverrideEffect.DENY, expires_at=EARLIER)

    assert _read(world) == ({READ}, Counter([_assigned(READ, READER)]))


@pytest.mark.parametrize("expires_at", [LATER, TIME], ids=["later", "equal"])
def test_an_override_expiring_at_or_after_the_decision_time_is_active(world, expires_at):
    override_id = add_override(world.engine, SUBJECT, READ, OverrideEffect.GRANT, expires_at=expires_at)

    assert _read(world) == ({READ}, Counter([_overridden(READ, override_id, expires_at=expires_at)]))


def test_a_permission_in_both_role_parts_gives_one_row(world):
    add_role(world.engine, "both", [(READ, RolePermissionSource.REGISTRY), (READ, RolePermissionSource.TRANSLATED)])
    add_assignment(world.engine, SUBJECT, "both")

    assert _read(world) == ({READ}, Counter([_assigned(READ, "both")]))


def test_a_permission_only_in_the_translated_part_of_a_role_counts(world):
    add_role(world.engine, TRANSLATED_ROLE, [(WRITE, RolePermissionSource.TRANSLATED)])
    add_assignment(world.engine, SUBJECT, TRANSLATED_ROLE)

    assert _read(world) == ({WRITE}, Counter([_assigned(WRITE, TRANSLATED_ROLE)]))


def test_a_retired_permission_is_not_held(world):
    add_assignment(world.engine, SUBJECT, RETIRED_ROLE)
    add_override(world.engine, SUBJECT, OLD, OverrideEffect.GRANT)

    assert _read(world) == (set(), Counter())


def test_a_deny_of_a_retired_permission_removes_nothing(world):
    add_assignment(world.engine, SUBJECT, READER)
    add_override(world.engine, SUBJECT, OLD, OverrideEffect.DENY)

    assert _read(world) == ({READ}, Counter([_assigned(READ, READER)]))


def test_an_inactive_subject_holds_nothing(world):
    add_assignment(world.engine, INACTIVE, READER)
    add_override(world.engine, INACTIVE, WRITE, OverrideEffect.GRANT)

    assert _read(world, subject_id=INACTIVE) == (set(), Counter())


PLATFORM_ADMIN = "platform-admin"
PROJECT_ADMIN_SUBJECT = "project-admin"
ORDINARY = "ordinary"
ASSISTANT_MANAGE_ANY = "assistant:manage-any"
DATA_SOURCE_VIEW_ANY = "data-source:view-any"
ASSISTANT_SLICE = (("class", PermissionClass.ADMIN_SCOPE.name), ("type", ObjectType.ASSISTANT.name))


@pytest.fixture
def admins(sync_engine) -> Engine:
    sync(SHIPPED_REGISTRY)
    with sync_engine.begin() as connection:
        for subject_id in (PLATFORM_ADMIN, PROJECT_ADMIN_SUBJECT, ORDINARY):
            connection.execute(insert(acs_subject).values(id=subject_id, active=True))
    add_assignment(sync_engine, PLATFORM_ADMIN, ADMIN)
    add_override(sync_engine, PLATFORM_ADMIN, ASSISTANT_MANAGE_ANY, OverrideEffect.DENY)
    add_override(sync_engine, PLATFORM_ADMIN, DATA_SOURCE_VIEW_ANY, OverrideEffect.DENY)
    for _ in range(2):
        add_assignment(sync_engine, PROJECT_ADMIN_SUBJECT, PROJECT_ADMIN, add_lifetime(sync_engine, []))
    ended = add_lifetime(sync_engine, [])
    add_assignment(sync_engine, PROJECT_ADMIN_SUBJECT, PROJECT_ADMIN, ended)
    end_lifetime(sync_engine, ended)
    add_override(sync_engine, PROJECT_ADMIN_SUBJECT, ASSISTANT_MANAGE_ANY, OverrideEffect.DENY)
    add_override(sync_engine, ORDINARY, ASSISTANT_MANAGE_ANY, OverrideEffect.GRANT)
    add_override(sync_engine, ORDINARY, DATA_SOURCE_VIEW_ANY, OverrideEffect.GRANT)
    return sync_engine


def _held(engine: Engine, subject_id: str, slice_by: relation.HeldSlice = ()) -> list[dict]:
    binds = {**relation.subject_binds(subject_id, SubjectType.USER), relation.TIME_PARAM: TIME}
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(relation.held_rows(slice_by), binds).mappings()]


def _counted(rows: list[dict]) -> Counter:
    return Counter(tuple(sorted(row.items())) for row in rows)


@pytest.mark.parametrize("subject_id", [PLATFORM_ADMIN, PROJECT_ADMIN_SUBJECT, ORDINARY])
def test_the_assistant_slice_of_the_held_rows_is_the_full_held_rows_filtered_by_class_and_type(admins, subject_id):
    full = _held(admins, subject_id)
    expected = [
        row
        for row in full
        if row["permission_class"] == PermissionClass.ADMIN_SCOPE and row["any_type"] == ObjectType.ASSISTANT
    ]

    sliced = _held(admins, subject_id, ASSISTANT_SLICE)

    assert _counted(sliced) == _counted(expected)
    assert len(sliced) < len(full)
    assert any(row["permission_code"] == ASSISTANT_MANAGE_ANY for row in sliced)


@pytest.mark.parametrize("subject_id", [PLATFORM_ADMIN, PROJECT_ADMIN_SUBJECT])
def test_the_assistant_slice_keeps_the_deny_of_an_any_code_and_every_row_it_marks(admins, subject_id):
    sliced = _held(admins, subject_id, ASSISTANT_SLICE)

    manage_any = [row for row in sliced if row["permission_code"] == ASSISTANT_MANAGE_ANY]
    assert sum(row["deny"] for row in manage_any) == 1
    assert len(manage_any) > 1
    assert all(row["denied"] for row in manage_any)
    assert not any(row["denied"] for row in sliced if row["permission_code"] != ASSISTANT_MANAGE_ANY)


def test_a_slice_on_a_column_outside_the_permission_row_stops_the_builder():
    with pytest.raises(relation.NotAPermissionColumnError):
        relation.held_rows((("scope_key", ObjectType.ASSISTANT.name),))


def test_a_slice_on_a_permission_code_stops_the_builder():
    with pytest.raises(relation.NotARuleConstantError):
        relation.held_rows((("class", ASSISTANT_MANAGE_ANY),))
