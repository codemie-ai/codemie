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

from itertools import product
from random import Random
from typing import NamedTuple

import pytest
from sqlalchemy import Executable, not_, select
from sqlalchemy.engine import Connection

from codemie_acs.models import acs_object
from codemie_acs.repository import relation
from codemie_acs.service import statements
from codemie_acs.service.registry import field_updates, list_operation, object_operation_names
from codemie_acs.service.registry.entries import OperationKey
from codemie_acs.service.registry.field_rules import field_access
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, SubjectType, Verb
from tests.codemie_acs.access_rule import AccessRule, GovernedObject, World
from tests.codemie_acs.access_world import NOW, SUBJECTS, TYPES, random_world, write_world
from tests.codemie_acs.conftest import seed_shipped_registry

PAGE = acs_object.alias(relation.PAGE_ALIAS)


class Row(NamedTuple):
    listed: bool
    verbs: frozenset[Verb]
    operations: dict[str, bool]
    fields: dict[str, str]


@pytest.fixture(params=range(2), ids="world-{}".format)
def world(request, sync_engine) -> World:
    seed_shipped_registry()
    written = random_world(Random(request.param))
    with sync_engine.begin() as connection:
        write_world(connection, written)
    return written


def _binds(subject: str) -> dict:
    return {**relation.subject_binds(subject, SubjectType.USER), relation.TIME_PARAM: NOW}


def _held(names: list[str] | None) -> frozenset[Verb]:
    return frozenset(Verb[name] for name in names or ())


def _page(connection: Connection, subject: str, target_type: ObjectType) -> dict[str, Row]:
    pieces = statements.list_statement(target_type, list_operation(target_type), PAGE.c.id)
    columns = [
        pieces.verbs.label("verbs"),
        statements.row_operations(target_type, PAGE.c.id).label("operations"),
        statements.row_fields(target_type, PAGE.c.id).label("fields"),
        *(arm.label(f"arm_{number}") for number, arm in enumerate(pieces.arms)),
    ]
    page = select(PAGE.c.id, *columns).where(PAGE.c.type == target_type)
    rows = {}
    for id_, verbs, operations, fields, *arms in connection.execute(page, _binds(subject)):
        assert sum(arms) <= 1
        rows[id_] = Row(any(arms), _held(verbs), operations, fields)
    return rows


def _expected_row(rule: AccessRule, target: GovernedObject) -> Row:
    def allowed(name: str) -> bool:
        return rule.allows_on(rule.world.operations[OperationKey(name, target.type)], target)

    verbs = rule.verbs(target)
    return Row(
        listed=allowed(list_operation(target.type)),
        verbs=verbs,
        operations={name: allowed(name) for name in object_operation_names(target.type)},
        fields={
            entry.field: field_access(entry, verbs, allowed(update)) for entry, update in field_updates(target.type)
        },
    )


def test_a_page_lists_the_objects_and_gives_the_verbs_operations_and_fields_of_the_access_rule(sync_engine, world):
    with sync_engine.connect() as connection:
        for subject, target_type in product(SUBJECTS, TYPES):
            rule = AccessRule(world, subject)
            expected = {item.id: _expected_row(rule, item) for item in world.objects if item.type is target_type}

            assert _page(connection, subject, target_type) == expected, (subject, target_type)


def _an_operation(random: Random, target_type: ObjectType) -> OperationKey:
    return OperationKey(random.choice(object_operation_names(target_type)), target_type)


def test_the_object_statement_gives_the_verbs_the_verdict_and_the_live_project_of_the_access_rule(sync_engine, world):
    random = Random(0)
    with sync_engine.connect() as connection:
        for subject, target in product(SUBJECTS, world.objects):
            rule, key = AccessRule(world, subject), _an_operation(random, target.type)
            decision = statements.object_statement(target.type, key.name)
            row = connection.execute(decision, {**_binds(subject), relation.OBJECT_PARAM: target.id}).one()
            project = str(target.project) if target.project and world.is_live(target.project) else None

            assert _held(row.acs_verbs) == rule.verbs(target), (subject, target, key)
            assert row.acs_allowed is rule.allows_on(world.operations[key], target), (subject, target, key)
            assert row.acs_project_key == project, (subject, target, key)


def test_the_context_statement_gives_the_verdict_of_the_access_rule_in_the_live_project_of_the_name(sync_engine, world):
    live = {item.name: key for key, item in world.projects.items() if item.live}
    names = Random(0).sample(SHIPPED_REGISTRY.context_operations, 15)
    with sync_engine.connect() as connection:
        for subject, name, project in product(SUBJECTS, names, [None, "missing", *live]):
            binds = {**_binds(subject), relation.PROJECT_NAME_PARAM: project}
            allowed = connection.execute(statements.context_statement(name), binds).one()[0]
            operation = world.operations[OperationKey(name, None)]

            assert allowed is AccessRule(world, subject).allows(operation, live.get(project)), (subject, name, project)


def _permissions(connection: Connection, statement: Executable, subject: str, project: str | None) -> set:
    rows = connection.execute(statement, {**_binds(subject), relation.PROJECT_NAME_PARAM: project})
    return {tuple(tuple(value) if isinstance(value, list) else value for value in row) for row in rows}


def test_the_capability_reads_give_the_permissions_the_access_rule_holds(sync_engine, world):
    live = {item.name: key for key, item in world.projects.items() if item.live}
    provenance = relation.permission_provenance().subquery()
    sources = select(provenance.c.permission_code).where(not_(provenance.c.denied))
    with sync_engine.connect() as connection:
        for subject in SUBJECTS:
            rule = AccessRule(world, subject)
            scoped = {(code, name) for name, key in live.items() for code in rule.held(key) - rule.held(None)}
            given = _permissions(connection, relation.scoped_permissions(), subject, None)

            assert {(code, name) for code, names in given for name in names} == scoped, subject
            for project in (None, "missing", *live):
                held = {(code,) for code in rule.held(live.get(project))}
                assert _permissions(connection, relation.effective_permissions(), subject, project) == held, subject
                assert _permissions(connection, sources, subject, project) == held, subject
