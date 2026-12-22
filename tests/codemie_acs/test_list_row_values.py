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
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest
from sqlalchemy import Text, bindparam, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import aliased

from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie_acs.repository import relation
from codemie_acs import api
from codemie_acs.service import statements
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import PAGE_ALIAS, PageRow, abilities_of
from codemie_acs.service.native import NativeImplementation
from codemie_acs.service.registry import list_operation
from codemie_acs.service.registry.checks import any_code
from codemie_acs.service.registry.entries import FieldProjection
from codemie_acs.service.registry.field_rules import FieldUpdateOperationError, field_access, field_update_operation
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.vocabulary import FieldAccess, Grade, ObjectType, OverrideEffect, PrincipalKind, SubjectType, Verb
from tests.codemie_acs.acs_rows import (
    add_grant,
    add_lifetime,
    add_object,
    add_override,
    add_subject,
    assign_permissions,
)
from tests.codemie_acs.legacy_rows import save_assistant
from tests.codemie_acs.test_registrations import MODELS

OWNER = "owner"
HOLDER = "holder"
ASSISTANT_ID = "assistant-1"
CONVERSATION_ID = "conversation-1"
ASSISTANT = ObjectType.ASSISTANT
CONVERSATION = ObjectType.CONVERSATION
TYPES = list(MODELS)
SYSTEM_PROMPT_UPDATE = "assistant.update.system-prompt"
SYSTEM_PROMPT_PERMISSION = "assistant:update:system-prompt"
PAGE_ID = "acs_page_id"
ASSISTANT_OPERATIONS = sorted(key.name for key in SHIPPED_REGISTRY.object_operation_verbs if key.type is ASSISTANT)
MATERIALIZED_HELD = "acs_held_operation AS MATERIALIZED"


def _operation_names(object_type: ObjectType) -> list[str]:
    return sorted(key.name for key in SHIPPED_REGISTRY.object_operation_verbs if key.type is object_type)


def _field_names(object_type: ObjectType) -> list[str]:
    return sorted(entry.field for entry in SHIPPED_REGISTRY.projections if entry.type is object_type)


def _id_column(object_type: ObjectType):
    return MODELS[object_type].__table__.c.id


def _page():
    return select(bindparam(PAGE_ID, type_=Text).label("id")).subquery(PAGE_ALIAS)


class World(NamedTuple):
    engine: Engine
    project_key: int
    other_project_key: int


@pytest.fixture
def world(sync_engine) -> World:
    sync(SHIPPED_REGISTRY)
    add_subject(sync_engine, OWNER)
    add_subject(sync_engine, HOLDER)
    project_key = add_lifetime(sync_engine, (OWNER,))
    other_project_key = add_lifetime(sync_engine, ())
    add_object(sync_engine, ASSISTANT, ASSISTANT_ID, OWNER, project_key)
    add_object(sync_engine, CONVERSATION, CONVERSATION_ID, OWNER, None)
    return World(sync_engine, project_key, other_project_key)


def _binds(subject_id: str, object_id: str) -> dict[str, Any]:
    return {
        **relation.subject_binds(subject_id, SubjectType.USER),
        relation.TIME_PARAM: datetime.now(UTC),
        PAGE_ID: object_id,
    }


def _row(world: World, column, object_id: str, subject_id: str = HOLDER):
    with world.engine.connect() as connection:
        return connection.execute(select(column).select_from(_page()), _binds(subject_id, object_id)).scalar_one()


def _operations(world: World, object_type: ObjectType, object_id: str, subject_id: str = HOLDER) -> dict[str, bool]:
    column = statements.row_operations(object_type, _id_column(object_type))
    return _row(world, column, object_id, subject_id)


def _fields(world: World, object_type: ObjectType, object_id: str, subject_id: str = HOLDER) -> dict[str, str]:
    return _row(world, statements.row_fields(object_type, _id_column(object_type)), object_id, subject_id)


def _object_allowed(world: World, object_type: ObjectType, operation: str, object_id: str, subject_id: str) -> bool:
    decision = statements.object_statement(object_type, operation)
    binds = {
        **relation.subject_binds(subject_id, SubjectType.USER),
        relation.OBJECT_PARAM: object_id,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with world.engine.connect() as connection:
        return connection.execute(select(decision.allowed), binds).scalar_one()


def _hold_edit(world: World) -> None:
    add_grant(world.engine, ASSISTANT_ID, PrincipalKind.USER, HOLDER, Grade.EDIT, ASSISTANT)
    assign_permissions(
        world.engine, HOLDER, ["assistant:update", SYSTEM_PROMPT_PERMISSION, "assistant:read"], world.project_key
    )


def _hold_edit_with_a_denied_system_prompt(world: World) -> None:
    _hold_edit(world)
    add_override(world.engine, HOLDER, SYSTEM_PROMPT_PERMISSION, OverrideEffect.DENY)


def _hold_view(world: World) -> None:
    add_grant(world.engine, ASSISTANT_ID, PrincipalKind.USER, HOLDER, Grade.VIEW, ASSISTANT)
    assign_permissions(world.engine, HOLDER, ["assistant:read"], world.project_key)


def _hold_any_edit(world: World) -> None:
    assign_permissions(world.engine, HOLDER, [any_code(ASSISTANT, Verb.EDIT)], world.project_key)


def _hold_nothing(_world: World) -> None:
    return None


def _hold_the_conversation(world: World) -> None:
    add_grant(world.engine, CONVERSATION_ID, PrincipalKind.USER, HOLDER, Grade.VIEW, CONVERSATION)
    assign_permissions(world.engine, HOLDER, ["conversation:read"])


ASSISTANT_STATES: dict[str, Callable[[World], None]] = {
    "nothing": _hold_nothing,
    "view": _hold_view,
    "edit": _hold_edit,
    "edit-with-denied-system-prompt": _hold_edit_with_a_denied_system_prompt,
    "any-edit": _hold_any_edit,
}


@pytest.mark.parametrize("state", ASSISTANT_STATES.values(), ids=ASSISTANT_STATES.keys())
def test_each_assistant_row_operation_equals_the_object_statement_allowed(state, world):
    state(world)

    operations = _operations(world, ASSISTANT, ASSISTANT_ID)

    assert sorted(operations) == ASSISTANT_OPERATIONS
    for name in ASSISTANT_OPERATIONS:
        assert operations[name] is _object_allowed(world, ASSISTANT, name, ASSISTANT_ID, HOLDER), name


def test_the_row_operations_of_a_holder_and_a_deny_differ_on_the_denied_operation(world):
    _hold_edit_with_a_denied_system_prompt(world)

    operations = _operations(world, ASSISTANT, ASSISTANT_ID)

    assert operations["assistant.update"] is True
    assert operations[SYSTEM_PROMPT_UPDATE] is False


@pytest.mark.parametrize("state", [_hold_nothing, _hold_the_conversation], ids=["nothing", "view"])
def test_each_row_operation_of_a_type_with_no_project_equals_the_object_statement_allowed(state, world):
    state(world)

    operations = _operations(world, CONVERSATION, CONVERSATION_ID)

    assert sorted(operations) == _operation_names(CONVERSATION)
    for name in _operation_names(CONVERSATION):
        assert operations[name] is _object_allowed(world, CONVERSATION, name, CONVERSATION_ID, HOLDER), name
    assert any(operations.values()) is (state is _hold_the_conversation)


def test_the_owner_of_a_conversation_has_the_row_operations_of_the_object_statement(world):
    assign_permissions(world.engine, OWNER, ["conversation:read"])

    operations = _operations(world, CONVERSATION, CONVERSATION_ID, OWNER)

    for name in _operation_names(CONVERSATION):
        assert operations[name] is _object_allowed(world, CONVERSATION, name, CONVERSATION_ID, OWNER), name
    assert operations["conversation.read"] is True


@pytest.mark.parametrize("object_type", TYPES)
def test_the_row_columns_of_each_type_have_one_key_for_each_operation_and_each_projection(object_type, world):
    operations = _operations(world, object_type, "missing")
    fields = _fields(world, object_type, "missing")

    assert sorted(operations) == _operation_names(object_type)
    assert f"{object_type.value}.list" in operations
    assert set(operations.values()) == {False}
    assert sorted(fields) == _field_names(object_type)
    assert set(fields.values()) <= {FieldAccess.HIDDEN}


def _assistant_field_values(world: World) -> dict[str, str]:
    return _fields(world, ASSISTANT, ASSISTANT_ID)


def test_a_holder_of_no_verb_has_every_assistant_field_hidden(world):
    assert set(_assistant_field_values(world).values()) == {FieldAccess.HIDDEN}


def test_a_holder_of_view_only_has_every_assistant_field_hidden(world):
    _hold_view(world)

    assert set(_assistant_field_values(world).values()) == {FieldAccess.HIDDEN}


def test_a_holder_of_edit_has_every_assistant_field_editable(world):
    _hold_edit(world)

    fields = _assistant_field_values(world)

    assert sorted(fields) == _field_names(ASSISTANT)
    assert set(fields.values()) == {FieldAccess.EDITABLE}


def test_a_deny_on_the_system_prompt_update_makes_that_field_read_only_while_edit_is_held(world):
    _hold_edit_with_a_denied_system_prompt(world)

    fields = _assistant_field_values(world)
    operations = _operations(world, ASSISTANT, ASSISTANT_ID)

    assert operations[SYSTEM_PROMPT_UPDATE] is False
    assert fields["system_prompt"] == FieldAccess.READ_ONLY
    assert {value for name, value in fields.items() if name != "system_prompt"} == {FieldAccess.EDITABLE}


def test_a_field_without_its_own_permission_follows_the_update_operation_of_its_type(world):
    _hold_edit(world)

    fields = _assistant_field_values(world)

    assert fields["system_prompt_history"] == FieldAccess.EDITABLE
    assert fields["system_prompt"] == FieldAccess.EDITABLE


def test_a_deny_on_the_update_permission_of_a_type_makes_every_field_without_its_own_permission_read_only(world):
    _hold_edit(world)
    add_override(world.engine, HOLDER, "assistant:update", OverrideEffect.DENY)

    fields = _assistant_field_values(world)
    operations = _operations(world, ASSISTANT, ASSISTANT_ID)

    assert operations["assistant.update"] is False
    assert fields["system_prompt_history"] == FieldAccess.READ_ONLY
    assert fields["versions[].system_prompt"] == FieldAccess.READ_ONLY
    assert {fields[name] for name in fields if name != "system_prompt"} == {FieldAccess.READ_ONLY}


def _hold_the_conversation_at(world: World, grade: Grade, *permissions: str) -> None:
    add_grant(world.engine, CONVERSATION_ID, PrincipalKind.USER, HOLDER, grade, CONVERSATION)
    assign_permissions(world.engine, HOLDER, ["conversation:read", *permissions])


def test_the_history_of_a_conversation_is_read_only_for_a_viewer_and_follows_the_edit_history_operation(world):
    _hold_the_conversation_at(world, Grade.VIEW, "conversation:update")
    assert _fields(world, CONVERSATION, CONVERSATION_ID) == {"history": FieldAccess.READ_ONLY}

    add_grant(world.engine, CONVERSATION_ID, PrincipalKind.USER, HOLDER, Grade.EDIT, CONVERSATION)
    assert _fields(world, CONVERSATION, CONVERSATION_ID) == {"history": FieldAccess.READ_ONLY}

    add_grant(world.engine, CONVERSATION_ID, PrincipalKind.USER, HOLDER, Grade.MANAGE, CONVERSATION)

    editable = _object_allowed(world, CONVERSATION, "conversation.edit-history", CONVERSATION_ID, HOLDER)
    assert editable is True
    assert _fields(world, CONVERSATION, CONVERSATION_ID) == {"history": FieldAccess.EDITABLE}


def test_a_deny_on_the_conversation_update_permission_makes_the_history_read_only_for_a_manager(world):
    _hold_the_conversation_at(world, Grade.MANAGE, "conversation:update")
    add_override(world.engine, HOLDER, "conversation:update", OverrideEffect.DENY)

    assert _fields(world, CONVERSATION, CONVERSATION_ID) == {"history": FieldAccess.READ_ONLY}


def _list_access(object_type: ObjectType, subject: str = HOLDER):
    context = make_context(User(id=subject, username=subject, name=subject), "corr")
    return NativeImplementation().list_access(context, object_type, list_operation(object_type), MODELS[object_type])


@pytest.mark.parametrize("object_type", TYPES)
def test_the_typed_list_access_carries_the_row_columns_of_its_type(object_type):
    access = _list_access(object_type)

    assert access.operations is not None
    assert access.fields is not None
    assert relation.sql_text(access.operations) == relation.sql_text(
        statements.row_operations(object_type, _id_column(object_type))
    )
    assert relation.sql_text(access.fields) == relation.sql_text(
        statements.row_fields(object_type, _id_column(object_type))
    )


def test_the_page_statement_holds_both_columns_outside_the_paged_subquery(world):
    saved = save_assistant()
    add_object(world.engine, ASSISTANT, saved.id, OWNER, world.project_key)
    add_grant(world.engine, saved.id, PrincipalKind.USER, HOLDER, Grade.EDIT, ASSISTANT)
    assign_permissions(world.engine, HOLDER, ["assistant:update", SYSTEM_PROMPT_PERMISSION], world.project_key)
    access = _list_access(ASSISTANT)
    position = func.row_number().over(order_by=Assistant.id).label("page_position")
    inner = select(Assistant, position).where(Assistant.id == saved.id).limit(10).subquery(PAGE_ALIAS)
    page = select(aliased(Assistant, inner), access.verbs, access.operations, access.fields)

    text = relation.sql_text(page)

    assert "jsonb_build_object" not in relation.sql_text(inner.element)
    assert text.count("jsonb_build_object") >= 2
    with world.engine.connect() as connection:
        row = connection.execute(page, access.params).one()
    verbs, operations, fields = row[-3:]
    assert sorted(verbs) == ["EDIT", "USE", "VIEW"]
    assert operations[SYSTEM_PROMPT_UPDATE] is True
    assert fields["system_prompt"] == FieldAccess.EDITABLE


def test_field_access_is_hidden_without_the_verb_and_follows_the_update_with_it():
    projection = FieldProjection(ObjectType.CONVERSATION, "history", Verb.VIEW)

    assert field_access(projection, frozenset(), True) is FieldAccess.HIDDEN
    assert field_access(projection, frozenset({Verb.EDIT}), True) is FieldAccess.HIDDEN
    assert field_access(projection, frozenset({Verb.VIEW}), False) is FieldAccess.READ_ONLY
    assert field_access(projection, frozenset({Verb.VIEW}), True) is FieldAccess.EDITABLE


def test_the_update_operation_of_a_projection_is_the_object_operation_of_its_type_carrying_the_permission():
    projection = next(entry for entry in SHIPPED_REGISTRY.projections if entry.update_permission is not None)
    plain = FieldProjection(projection.type, "plain", Verb.EDIT, update_operation="assistant.update")
    unnamed = FieldProjection(projection.type, "unnamed", Verb.EDIT)

    assert field_update_operation(SHIPPED_REGISTRY.operations, projection) == SYSTEM_PROMPT_UPDATE
    assert field_update_operation(SHIPPED_REGISTRY.operations, plain) == "assistant.update"
    with pytest.raises(FieldUpdateOperationError):
        field_update_operation(SHIPPED_REGISTRY.operations, unnamed)


def _page_rows(world: World, access, ids: list[str]) -> list[PageRow]:
    inner = select(Assistant.id).where(Assistant.id.in_(ids)).subquery(PAGE_ALIAS)
    page = select(inner.c.id, access.verbs, access.operations, access.fields).order_by(inner.c.id)
    with world.engine.connect() as connection:
        rows = connection.execute(page, access.params).all()
    return [PageRow(item=row.id, verbs=row[1], operations=row[2], fields=row[3]) for row in rows]


def _verdict_verbs(world: World, object_id: str) -> frozenset[Verb]:
    decision = statements.object_statement(ASSISTANT, "assistant.read")
    binds = {
        **relation.subject_binds(HOLDER, SubjectType.USER),
        relation.OBJECT_PARAM: object_id,
        relation.TIME_PARAM: datetime.now(UTC),
    }
    with world.engine.connect() as connection:
        return frozenset(Verb[name] for name in connection.execute(select(decision.verbs), binds).scalar_one() or ())


def _verdict_fields(world: World, verbs: frozenset[Verb], object_id: str) -> dict[str, FieldAccess]:
    values = {}
    for projection in SHIPPED_REGISTRY.projections:
        if projection.type is not ASSISTANT:
            continue
        update = field_update_operation(SHIPPED_REGISTRY.operations, projection)
        allowed = Verb.EDIT in verbs if update is None else _object_allowed(world, ASSISTANT, update, object_id, HOLDER)
        values[projection.field] = field_access(projection, verbs, allowed)
    return values


def _hold_saved_edit_with_a_denied_system_prompt(world: World, object_id: str) -> None:
    add_object(world.engine, ASSISTANT, object_id, OWNER, world.project_key)
    add_grant(world.engine, object_id, PrincipalKind.USER, HOLDER, Grade.EDIT, ASSISTANT)
    assign_permissions(world.engine, HOLDER, ["assistant:update", SYSTEM_PROMPT_PERMISSION], world.project_key)
    add_override(world.engine, HOLDER, SYSTEM_PROMPT_PERMISSION, OverrideEffect.DENY)


@pytest.mark.parametrize("held", [True, False], ids=["edit-with-denied-system-prompt", "nothing"])
def test_the_native_page_readers_equal_the_values_of_the_object_verdict_of_the_row(held, world):
    saved = save_assistant()
    if held:
        _hold_saved_edit_with_a_denied_system_prompt(world, saved.id)
    else:
        add_object(world.engine, ASSISTANT, saved.id, OWNER, world.project_key)
    access = _list_access(ASSISTANT)
    rows = _page_rows(world, access, [saved.id])
    verbs = _verdict_verbs(world, saved.id)

    abilities = api.page_user_abilities(access, rows)
    [values] = api.page_row_verbs(access, rows)

    assert held == bool(verbs)
    assert abilities == [abilities_of(verbs)]
    assert values.verbs == verbs
    assert values.operations == {
        name: _object_allowed(world, ASSISTANT, name, saved.id, HOLDER) for name in ASSISTANT_OPERATIONS
    }
    assert values.fields == _verdict_fields(world, verbs, saved.id)
    assert (values.publish_missing, values.edit_locked) == ([], False)
    if held:
        assert values.operations[SYSTEM_PROMPT_UPDATE] is False
        assert values.fields["system_prompt"] == FieldAccess.READ_ONLY


def test_the_native_user_abilities_read_only_the_verbs_of_the_row():
    access = _list_access(ASSISTANT)

    assert api.page_user_abilities(access, [PageRow(item=None, verbs=["VIEW", "EDIT"])]) == [["read", "write"]]
