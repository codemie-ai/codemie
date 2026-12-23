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
from collections.abc import Sequence
from typing import NamedTuple

from sqlalchemy import ColumnElement, FromClause, ScalarSelect, any_, case, func
from sqlalchemy import select, true
from sqlalchemy.dialects.postgresql import JSONB, array

from codemie_acs.repository.relation import ObjectRule, OperationRef, TypeFacts, object_rule, rule_literal, text_literal
from codemie_acs.vocabulary import FieldAccess, Verb


class RowField(NamedTuple):
    name: str
    verb: Verb
    update: OperationRef


def _items(**columns: Sequence[ColumnElement[str]]) -> FromClause:
    rows = func.unnest(*(array(list(values)) for values in columns.values()))
    return rows.table_valued(*columns).render_derived(name="acs_item")


def _json_object(
    rule: ObjectRule, items: FromClause, operation: ColumnElement[str], value: ColumnElement
) -> ScalarSelect:
    source = rule.source.join(items, true()).outerjoin(rule.operation, rule.operation.c.name == operation)
    values = func.jsonb_object_agg(items.c.name, value, type_=JSONB)
    return select(values).select_from(source).add_cte(rule.held, nest_here=True).scalar_subquery()


@functools.cache
def row_operations(facts: TypeFacts, operations: tuple[OperationRef, ...], row_id: ColumnElement[str]) -> ScalarSelect:
    rule = object_rule(facts, operations, row_id)
    items = _items(name=[text_literal(operation.name) for operation in operations])
    return _json_object(rule, items, items.c.name, rule.allowed)


@functools.cache
def row_fields(facts: TypeFacts, fields: tuple[RowField, ...], row_id: ColumnElement[str]) -> ScalarSelect:
    if not fields:
        return select(func.jsonb_build_object(type_=JSONB)).scalar_subquery()
    rule = object_rule(facts, tuple(dict.fromkeys(field.update for field in fields)), row_id)
    items = _items(
        name=[text_literal(field.name) for field in fields],
        verb=[rule_literal(field.verb.name) for field in fields],
        operation=[text_literal(field.update.name) for field in fields],
    )
    editable = case((rule.allowed, text_literal(FieldAccess.EDITABLE)), else_=text_literal(FieldAccess.READ_ONLY))
    access = case((items.c.verb == any_(rule.verbs), editable), else_=text_literal(FieldAccess.HIDDEN))
    return _json_object(rule, items, items.c.operation, access)
