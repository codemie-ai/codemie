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

import functools
import re
from collections.abc import Sequence
from typing import NamedTuple

from sqlalchemy import (
    ColumnElement,
    FromClause,
    ScalarSelect,
    Text,
    any_,
    case,
    false,
    func,
    literal_column,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB

from codemie_acs.repository.relation import (
    PAGE_ROW_ID,
    OperationRef,
    TypeFacts,
    list_verbs,
    object_decision,
    rule_literal,
)
from codemie_acs.vocabulary import FieldAccess, Verb

ROW_OBJECT_KEY_LIMIT = 50
ROW_JSON_KEY = re.compile(r"[A-Za-z0-9_.\[\]#=\-]+")
ROW_VERBS_LABEL = "acs_row_verbs"
ROW_OBJECT_LABEL = "acs_row_object"
ROW_UPDATE_LABEL = "acs_row_update_{}"
ROW_INPUTS_ALIAS = "acs_field_inputs"


class RowField(NamedTuple):
    name: str
    verb: Verb
    update: OperationRef


class NotAJsonKeyError(ValueError):
    pass


class RowObjectTooLargeError(ValueError):
    pass


def _json_key(name: str) -> ColumnElement[str]:
    if ROW_JSON_KEY.fullmatch(name) is None:
        raise NotAJsonKeyError(name)
    return literal_column(f"'{name}'", Text)


def json_object_expression(pairs: Sequence[tuple[str, ColumnElement]]) -> ColumnElement:
    if len(pairs) > ROW_OBJECT_KEY_LIMIT:
        raise RowObjectTooLargeError(f"{len(pairs)} keys are more than the {ROW_OBJECT_KEY_LIMIT} a row object holds")
    arguments = [part for name, value in pairs for part in (_json_key(name), value)]
    return func.jsonb_build_object(*arguments, type_=JSONB)


def _json_object(pairs: list[tuple[str, ColumnElement]], source: FromClause | None = None) -> ScalarSelect:
    query = select(json_object_expression(pairs).label(ROW_OBJECT_LABEL))
    return (query if source is None else query.select_from(source)).scalar_subquery()


@functools.cache
def row_operations(
    facts: TypeFacts, operations: tuple[OperationRef, ...], row_id: ColumnElement[str] = PAGE_ROW_ID
) -> ScalarSelect:
    return _json_object([(item.name, object_decision(facts, item, row_id).allowed) for item in operations])


def _field_access_case(held: ColumnElement[bool], update_allowed: ColumnElement[bool]) -> ColumnElement[str]:
    editable = case(
        (update_allowed, _access_literal(FieldAccess.EDITABLE)), else_=_access_literal(FieldAccess.READ_ONLY)
    )
    return case((func.coalesce(held, false()), editable), else_=_access_literal(FieldAccess.HIDDEN))


def _access_literal(access: FieldAccess) -> ColumnElement[str]:
    return literal_column(f"'{access.value}'", Text)


@functools.cache
def row_fields(
    facts: TypeFacts, fields: tuple[RowField, ...], row_id: ColumnElement[str] = PAGE_ROW_ID
) -> ScalarSelect:
    if not fields:
        return _json_object([])
    updates = tuple(dict.fromkeys(item.update for item in fields))
    inputs = select(
        list_verbs(facts, row_id).label(ROW_VERBS_LABEL),
        *(
            object_decision(facts, update, row_id).allowed.label(ROW_UPDATE_LABEL.format(index))
            for index, update in enumerate(updates)
        ),
    ).subquery(ROW_INPUTS_ALIAS)

    def held(verb: Verb) -> ColumnElement[bool]:
        return rule_literal(verb.name) == any_(inputs.c[ROW_VERBS_LABEL])

    def access(item: RowField) -> ColumnElement[str]:
        return _field_access_case(held(item.verb), inputs.c[ROW_UPDATE_LABEL.format(updates.index(item.update))])

    pairs = [(item.name, access(item)) for item in fields]
    return _json_object(pairs, inputs)
