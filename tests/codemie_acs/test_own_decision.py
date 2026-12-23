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

from dataclasses import replace
from datetime import UTC, datetime
from typing import NamedTuple

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.engine import Engine

from codemie.clients.postgres import transactional_session
from codemie_acs.models import acs_operation
from codemie_acs.repository import relation
from codemie.rest_api.security.user import User
from codemie_acs.repository.legacy_tables import settings
from codemie_acs.service import statements
from codemie_acs.service.authorize import authorize
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import OwnedTarget
from codemie_acs.service.errors import AcsNotFoundError
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.native import NativeImplementation
from codemie_acs.service.registry.entries import OwnedClassEntry, any_code
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.system_context import system_context
from codemie_acs.vocabulary import Grade, ObjectType, OperationVerb, OverrideEffect, PrincipalKind, SubjectType, Verb
from tests.codemie_acs.acs_rows import (
    add_grant,
    add_lifetime,
    add_object,
    add_override,
    add_project_name,
    add_subject,
    assign_permissions,
    set_operation,
)
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.conftest import seed_shipped_registry
from tests.codemie_acs.owned_classes import (
    GOVERNED_HOST_CLASS,
    GOVERNED_HOST_OPERATION,
    HOST_LESS_CLASS,
    HOST_LESS_OPERATION,
    HOST_LESS_OPERATION_WITH_NO_ANY,
    OWNED_REGISTRY,
    PROJECT_HOST_CLASS,
    PROJECT_HOST_OPERATION,
    HostLessRecord,
    ProjectHostRecord,
    save_governed_host_record,
    save_host_less_record,
    save_project_host_record,
)
from tests.codemie_acs.system_labels import (
    LISTED_OPERATIONS,
    LISTED_OWNED_OPERATION,
    TEST_LABEL,
    declare_test_label,
    seed_label_subject_rows,
)

OWNER = "owner"
HOLDER = "holder"
ASSISTANT_OWNER = "assistant-owner"
ASSISTANT_ID = "assistant-1"
PROJECT = "alpha"
OTHER_PROJECT = "beta"
UNKNOWN_PROJECT = "no-such-project"
MISSING_RECORD = "no-such-record"
MAPPING_MANAGE = "mapping:manage"
GUARDRAIL_MANAGE = "guardrail:manage"
GUARDRAIL_MANAGE_ANY = "guardrail:manage-any"
INTEGRATION_DELETE = "personal-integration:delete"
INTEGRATION_DELETE_ANY = "personal-integration:delete-any"
INTEGRATION_READ = "personal-integration:read"
ANONYMOUS = "anonymous"


class Verdict(NamedTuple):
    found: bool
    has_path: bool
    allowed: bool


class World(NamedTuple):
    engine: Engine
    project_key: int
    other_project_key: int
    mapping_id: str
    guardrail_id: str
    integration_id: str


@pytest.fixture
def world(sync_engine) -> World:
    seed_shipped_registry()
    for subject_id in (OWNER, HOLDER, ASSISTANT_OWNER):
        add_subject(sync_engine, subject_id)
    project_key = add_lifetime(sync_engine, ())
    other_project_key = add_lifetime(sync_engine, ())
    add_project_name(sync_engine, project_key, PROJECT)
    add_project_name(sync_engine, other_project_key, OTHER_PROJECT)
    add_object(sync_engine, ObjectType.ASSISTANT, ASSISTANT_ID, ASSISTANT_OWNER, project_key)
    return World(
        sync_engine,
        project_key,
        other_project_key,
        save_governed_host_record(OWNER, ASSISTANT_ID),
        save_project_host_record(OWNER, PROJECT),
        save_host_less_record(OWNER),
    )


def _run(
    world: World,
    owned: OwnedClassEntry,
    operation: str,
    subject_id: str,
    record_id: str,
    subject_type: SubjectType = SubjectType.USER,
) -> Verdict:
    binds = {
        **relation.subject_binds(subject_id, subject_type),
        relation.RECORD_ID_PARAM: record_id,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with world.engine.connect() as connection:
        row = connection.execute(statements.own_statement(owned, operation), binds).one()
    return Verdict(row.found, row.has_path, row.allowed)


def _mapping(world: World, subject_id: str = HOLDER) -> Verdict:
    return _run(world, GOVERNED_HOST_CLASS, GOVERNED_HOST_OPERATION, subject_id, world.mapping_id)


def _guardrail(world: World, subject_id: str = HOLDER, record_id: str | None = None) -> Verdict:
    return _run(world, PROJECT_HOST_CLASS, PROJECT_HOST_OPERATION, subject_id, record_id or world.guardrail_id)


def _integration(
    world: World, subject_id: str = HOLDER, operation: str = HOST_LESS_OPERATION, record_id: str | None = None
) -> Verdict:
    return _run(world, HOST_LESS_CLASS, operation, subject_id, record_id or world.integration_id)


def _holds(world: World, subject_id: str, *codes: str, project_key: int | None = None) -> None:
    assign_permissions(world.engine, subject_id, codes, project_key)


def _deny(world: World, subject_id: str, code: str) -> None:
    add_override(world.engine, subject_id, code, OverrideEffect.DENY)


def _use_grant(world: World, grade: Grade = Grade.USE) -> None:
    add_grant(world.engine, ASSISTANT_ID, PrincipalKind.USER, HOLDER, grade, ObjectType.ASSISTANT)


ALLOWED = Verdict(found=True, has_path=True, allowed=True)
NO_PATH = Verdict(found=True, has_path=False, allowed=False)
PATH_WITHOUT_PERMISSION = Verdict(found=True, has_path=True, allowed=False)
MISSING = Verdict(found=False, has_path=False, allowed=False)


def test_the_owner_of_a_governed_host_record_holding_the_permission_in_the_host_project_is_allowed(world):
    _holds(world, OWNER, MAPPING_MANAGE, project_key=world.project_key)

    assert _mapping(world, OWNER) == ALLOWED


def test_the_owner_of_a_project_host_record_holding_the_permission_in_its_project_is_allowed(world):
    _holds(world, OWNER, GUARDRAIL_MANAGE, project_key=world.project_key)

    assert _guardrail(world, OWNER) == ALLOWED


def test_the_owner_of_a_host_less_record_holding_the_permission_at_platform_scope_is_allowed(world):
    _holds(world, OWNER, INTEGRATION_DELETE)

    assert _integration(world, OWNER) == ALLOWED


def test_a_holder_of_the_operation_verb_on_the_host_is_allowed(world):
    _use_grant(world)
    _holds(world, HOLDER, MAPPING_MANAGE, project_key=world.project_key)

    assert _mapping(world) == ALLOWED


def test_a_holder_of_a_verb_below_the_operation_verb_on_the_host_has_no_path(world):
    _use_grant(world, Grade.VIEW)
    _holds(world, HOLDER, MAPPING_MANAGE, project_key=world.project_key)

    assert _mapping(world) == NO_PATH


def test_the_host_verb_is_the_one_the_operation_row_names_when_the_statement_runs(world):
    _use_grant(world, Grade.VIEW)
    _holds(world, HOLDER, MAPPING_MANAGE, project_key=world.project_key)

    set_operation(world.engine, GOVERNED_HOST_OPERATION, ObjectType.ASSISTANT, verb=OperationVerb.VIEW)

    assert _mapping(world) == ALLOWED


def test_the_any_permission_is_the_one_the_operation_row_names_when_the_statement_runs(world):
    _holds(world, HOLDER, INTEGRATION_DELETE, GUARDRAIL_MANAGE_ANY)
    assert _integration(world) == NO_PATH

    with world.engine.begin() as connection:
        connection.execute(
            update(acs_operation)
            .where(acs_operation.c.name == HOST_LESS_OPERATION, acs_operation.c.type.is_(None))
            .values(any_permission_code=GUARDRAIL_MANAGE_ANY)
        )

    assert _integration(world) == ALLOWED


def test_an_operation_row_with_no_verb_gives_no_host_verb_path(world):
    _use_grant(world)
    _holds(world, HOLDER, MAPPING_MANAGE, project_key=world.project_key)
    with world.engine.begin() as connection:
        connection.execute(
            update(acs_operation).where(acs_operation.c.name == GOVERNED_HOST_OPERATION).values(verb=None)
        )

    assert _mapping(world) == NO_PATH


@pytest.mark.parametrize(
    ("any_scope", "expected"),
    [("host project", ALLOWED), ("platform", ALLOWED), ("other project", NO_PATH)],
)
def test_a_holder_of_the_typed_any_permission_of_the_host_type_has_the_host_verb_path_only_in_its_scope(
    world, any_scope, expected
):
    _holds(world, HOLDER, MAPPING_MANAGE, project_key=world.project_key)
    scope_key = {"host project": world.project_key, "platform": None, "other project": world.other_project_key}
    _holds(world, HOLDER, any_code(ObjectType.ASSISTANT, Verb.USE), project_key=scope_key[any_scope])

    assert _mapping(world) == expected


def test_a_holder_of_the_named_any_permission_in_the_record_project_is_allowed(world):
    _holds(world, HOLDER, GUARDRAIL_MANAGE, GUARDRAIL_MANAGE_ANY, project_key=world.project_key)

    assert _guardrail(world) == ALLOWED


def test_a_holder_of_the_named_any_permission_at_platform_scope_is_allowed_a_host_less_record(world):
    _holds(world, HOLDER, INTEGRATION_DELETE, INTEGRATION_DELETE_ANY)

    assert _integration(world) == ALLOWED


def test_a_holder_of_the_named_any_permission_only_in_another_project_has_no_path(world):
    _holds(world, HOLDER, GUARDRAIL_MANAGE, project_key=world.project_key)
    _holds(world, HOLDER, GUARDRAIL_MANAGE_ANY, project_key=world.other_project_key)

    assert _guardrail(world) == NO_PATH


def test_an_any_permission_is_no_path_on_an_operation_that_names_none(world):
    _holds(world, HOLDER, INTEGRATION_READ, INTEGRATION_DELETE_ANY)

    assert _integration(world, operation=HOST_LESS_OPERATION_WITH_NO_ANY) == NO_PATH


@pytest.mark.parametrize(
    ("owned", "operation", "permission"),
    [
        (GOVERNED_HOST_CLASS, GOVERNED_HOST_OPERATION, MAPPING_MANAGE),
        (PROJECT_HOST_CLASS, PROJECT_HOST_OPERATION, GUARDRAIL_MANAGE),
        (HOST_LESS_CLASS, HOST_LESS_OPERATION, INTEGRATION_DELETE),
    ],
    ids=["governed host", "project host", "host-less"],
)
def test_a_stranger_holding_the_operation_permission_has_no_path(world, owned, operation, permission):
    _holds(world, HOLDER, permission)
    record_id = {
        GOVERNED_HOST_CLASS: world.mapping_id,
        PROJECT_HOST_CLASS: world.guardrail_id,
        HOST_LESS_CLASS: world.integration_id,
    }[owned]

    assert _run(world, owned, operation, HOLDER, record_id) == NO_PATH


def test_a_holder_of_the_named_any_permission_without_the_operation_permission_has_a_path_and_is_not_allowed(world):
    _holds(world, HOLDER, GUARDRAIL_MANAGE_ANY, project_key=world.project_key)

    assert _guardrail(world) == PATH_WITHOUT_PERMISSION


def test_an_owner_without_the_operation_permission_has_a_path_and_is_not_allowed(world):
    assert _integration(world, OWNER) == PATH_WITHOUT_PERMISSION


def test_an_inactive_owner_has_no_path(world):
    add_subject(world.engine, "inactive", active=False)
    _holds(world, "inactive", INTEGRATION_DELETE)

    assert _integration(world, "inactive", record_id=save_host_less_record("inactive")) == NO_PATH


def test_the_operation_permission_held_only_in_another_project_does_not_allow_the_owner(world):
    _holds(world, OWNER, GUARDRAIL_MANAGE, project_key=world.other_project_key)

    assert _guardrail(world, OWNER) == PATH_WITHOUT_PERMISSION


class DenyCase(NamedTuple):
    path: str
    subject_id: str
    codes: tuple[str, ...]


@pytest.mark.parametrize(
    "case",
    [
        DenyCase("owner", OWNER, (GUARDRAIL_MANAGE,)),
        DenyCase("any permission", HOLDER, (GUARDRAIL_MANAGE, GUARDRAIL_MANAGE_ANY)),
    ],
    ids=lambda case: case.path,
)
def test_a_deny_on_the_operation_permission_stops_the_owner_and_the_any_permission_path(world, case):
    _holds(world, case.subject_id, *case.codes, project_key=world.project_key)
    assert _guardrail(world, case.subject_id) == ALLOWED

    _deny(world, case.subject_id, GUARDRAIL_MANAGE)

    assert _guardrail(world, case.subject_id) == PATH_WITHOUT_PERMISSION


def test_a_deny_on_the_operation_permission_stops_the_host_verb_path(world):
    _use_grant(world)
    _holds(world, HOLDER, MAPPING_MANAGE, project_key=world.project_key)
    assert _mapping(world) == ALLOWED

    _deny(world, HOLDER, MAPPING_MANAGE)

    assert _mapping(world) == PATH_WITHOUT_PERMISSION


def test_a_deny_on_the_named_any_permission_closes_only_its_path(world):
    _holds(world, OWNER, INTEGRATION_DELETE, INTEGRATION_DELETE_ANY)
    _holds(world, HOLDER, INTEGRATION_DELETE, INTEGRATION_DELETE_ANY)
    _deny(world, OWNER, INTEGRATION_DELETE_ANY)
    _deny(world, HOLDER, INTEGRATION_DELETE_ANY)

    assert (_integration(world, OWNER), _integration(world, HOLDER)) == (ALLOWED, NO_PATH)


@pytest.mark.parametrize(
    ("record_project", "expected"),
    [(PROJECT, PATH_WITHOUT_PERMISSION), (OTHER_PROJECT, ALLOWED)],
)
def test_a_project_host_record_takes_its_context_from_its_project_column(world, record_project, expected):
    record_id = save_project_host_record(OWNER, record_project)
    _holds(world, OWNER, GUARDRAIL_MANAGE, project_key=world.other_project_key)

    assert _guardrail(world, OWNER, record_id) == expected


@pytest.mark.parametrize(("platform_scoped", "expected"), [(False, PATH_WITHOUT_PERMISSION), (True, ALLOWED)])
def test_a_project_host_record_of_a_project_with_no_live_lifetime_decides_on_platform_assignments(
    world, platform_scoped, expected
):
    record_id = save_project_host_record(OWNER, UNKNOWN_PROJECT)
    _holds(world, OWNER, GUARDRAIL_MANAGE, project_key=None if platform_scoped else world.project_key)

    assert _guardrail(world, OWNER, record_id) == expected


def test_a_host_less_record_decides_in_platform_context(world):
    _holds(world, OWNER, INTEGRATION_DELETE, project_key=world.project_key)

    assert _integration(world, OWNER) == PATH_WITHOUT_PERMISSION


def test_a_missing_record_is_not_found_and_not_allowed_for_a_platform_any_permission_holder(world):
    _holds(world, HOLDER, INTEGRATION_DELETE, INTEGRATION_DELETE_ANY)

    assert _integration(world, record_id=MISSING_RECORD) == MISSING


@pytest.mark.parametrize(
    ("owned", "operation"),
    [
        (GOVERNED_HOST_CLASS, GOVERNED_HOST_OPERATION),
        (PROJECT_HOST_CLASS, PROJECT_HOST_OPERATION),
        (HOST_LESS_CLASS, HOST_LESS_OPERATION),
    ],
    ids=["governed host", "project host", "host-less"],
)
def test_the_own_statement_holds_no_permission_code(owned, operation):
    text = relation.sql_text(statements.own_statement(owned, operation))

    assert [entry.code for entry in SHIPPED_REGISTRY.permissions if entry.code in text] == []


def test_two_owned_classes_that_differ_only_in_their_owner_get_their_own_statements():
    other_owner = replace(HOST_LESS_CLASS, owner=settings.c.project_name)

    first = relation.sql_text(statements.own_statement(HOST_LESS_CLASS, HOST_LESS_OPERATION))
    second = relation.sql_text(statements.own_statement(other_owner, HOST_LESS_OPERATION))

    assert first != second


def _anonymous_owns_a_host_less_record(world: World, *, subject_row: bool) -> str:
    record_id = save_host_less_record(ANONYMOUS)
    if subject_row:
        add_subject(world.engine, ANONYMOUS)
        _holds(world, ANONYMOUS, INTEGRATION_DELETE, INTEGRATION_DELETE_ANY)
    return record_id


@pytest.mark.parametrize("subject_row", [False, True], ids=["no-subject-row", "active-subject-row"])
def test_the_anonymous_subject_has_no_path_to_a_record_its_id_owns_whatever_the_subject_table_holds(world, subject_row):
    record_id = _anonymous_owns_a_host_less_record(world, subject_row=subject_row)

    verdict = _run(world, HOST_LESS_CLASS, HOST_LESS_OPERATION, ANONYMOUS, record_id, SubjectType.ANONYMOUS)
    assert verdict == NO_PATH


def test_a_user_subject_holding_the_rows_of_the_anonymous_id_is_allowed_the_record_it_owns(world):
    record_id = _anonymous_owns_a_host_less_record(world, subject_row=True)

    assert _run(world, HOST_LESS_CLASS, HOST_LESS_OPERATION, ANONYMOUS, record_id) == ALLOWED


@pytest.mark.parametrize(("subject_type", "listed"), [(SubjectType.USER, True), (SubjectType.ANONYMOUS, False)])
def test_the_own_list_holds_a_record_the_subject_id_owns_only_for_a_user_subject(world, subject_type, listed):
    record_id = _anonymous_owns_a_host_less_record(world, subject_row=True)
    id_column = HOST_LESS_CLASS.table.c[HOST_LESS_CLASS.id_column.name]
    listing = select(id_column).where(statements.own_list_statement(HOST_LESS_CLASS, HOST_LESS_OPERATION, id_column))
    binds = {**relation.subject_binds(ANONYMOUS, subject_type), relation.TIME_PARAM: datetime.now(UTC)}

    with world.engine.connect() as connection:
        ids = set(connection.execute(listing, binds).scalars())

    assert (record_id in ids) is listed


STANDARD_NOT_FOUND = (404, "Not found", None, None)
LABEL_ALLOWED = Verdict(found=True, has_path=False, allowed=True)
OWNED_CLASSES = (GOVERNED_HOST_CLASS, PROJECT_HOST_CLASS, HOST_LESS_CLASS)


def _label_verdicts(world: World, records: dict[str, str]) -> dict[tuple[str, str], Verdict]:
    return {
        (owned.table.name, operation): _run(
            world, owned, operation, TEST_LABEL, records[owned.table.name], SubjectType.SYSTEM
        )
        for owned in OWNED_CLASSES
        for operation in owned.operations
    }


def _listed_verdicts() -> dict[tuple[str, str], Verdict]:
    return {
        (owned.table.name, operation): LABEL_ALLOWED if (operation, None) in LISTED_OPERATIONS else NO_PATH
        for owned in OWNED_CLASSES
        for operation in owned.operations
    }


def _records(world: World, host_less_record: str | None = None) -> dict[str, str]:
    return {
        GOVERNED_HOST_CLASS.table.name: world.mapping_id,
        PROJECT_HOST_CLASS.table.name: world.guardrail_id,
        HOST_LESS_CLASS.table.name: host_less_record or world.integration_id,
    }


def test_the_rows_an_acs_subject_with_the_label_id_holds_give_the_label_no_other_owned_operation(world, monkeypatch):
    declare_test_label(monkeypatch, OWNED_REGISTRY)
    record_id = seed_label_subject_rows(world.engine, world.project_key, (ObjectType.ASSISTANT, ASSISTANT_ID))
    codes = [entry.code for entry in SHIPPED_REGISTRY.permissions]
    _holds(world, TEST_LABEL, *codes)
    _holds(world, TEST_LABEL, *codes, project_key=world.project_key)

    assert _label_verdicts(world, _records(world, record_id)) == _listed_verdicts()


def test_a_listed_owned_operation_on_a_missing_record_is_not_allowed_to_the_label(world, monkeypatch):
    declare_test_label(monkeypatch, OWNED_REGISTRY)

    verdict = _run(world, HOST_LESS_CLASS, LISTED_OWNED_OPERATION.name, TEST_LABEL, MISSING_RECORD, SubjectType.SYSTEM)

    assert verdict == MISSING


def test_in_enforce_authorize_refuses_a_listed_owned_operation_on_a_missing_record_with_the_standard_404(
    world, monkeypatch
):
    declare_test_label(monkeypatch, OWNED_REGISTRY)
    set_mode(world.engine, AcsMode.ENFORCE)

    with system_context(TEST_LABEL) as context, pytest.raises(AcsNotFoundError) as caught:
        authorize(context, LISTED_OWNED_OPERATION.name, OwnedTarget(HostLessRecord, MISSING_RECORD))

    assert (caught.value.code, caught.value.message, caught.value.details, caught.value.help) == STANDARD_NOT_FOUND


def test_in_enforce_authorize_allows_a_system_label_a_listed_owned_operation_on_a_record(world, monkeypatch):
    declare_test_label(monkeypatch, OWNED_REGISTRY)
    set_mode(world.engine, AcsMode.ENFORCE)

    with system_context(TEST_LABEL) as context:
        decision = authorize(context, LISTED_OWNED_OPERATION.name, OwnedTarget(HostLessRecord, world.integration_id))

    assert (decision.found, decision.has_path, decision.allowed) == (True, False, True)


def test_the_native_owned_check_carries_evidence_for_a_record_and_none_for_a_missing_one(world):
    user = User(id=HOLDER, username=HOLDER, name=HOLDER, email=f"{HOLDER}@example.com", project_names=[])
    context = make_context(user, "corr")

    with transactional_session() as session:
        xact_id = session.execute(text("SELECT pg_current_xact_id()::text")).scalar_one()
        found, missing = (
            NativeImplementation().check_owned(
                context, PROJECT_HOST_OPERATION, OwnedTarget(ProjectHostRecord, record_id), PROJECT_HOST_CLASS
            )
            for record_id in (world.guardrail_id, MISSING_RECORD)
        )

    assert (found.found, found.project_key, str(found.xact_id)) == (True, str(world.project_key), xact_id)
    assert found.snapshot
    assert (missing.found, missing.allowed) == (False, False)
    assert (missing.project_key, missing.xact_id, missing.snapshot) == (None, None, None)
    assert missing.decided_at is not None
