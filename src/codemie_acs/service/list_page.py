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

from collections.abc import Sequence
from typing import Any, NamedTuple

from sqlalchemy import Column, ColumnElement, Row, func, literal_column, union_all
from sqlalchemy.orm import aliased
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import ColumnClause, UnaryExpression
from sqlalchemy.sql.selectable import Select
from sqlalchemy.sql.visitors import replacement_traverse
from sqlmodel import select

from codemie_acs.service.decision import PAGE_ALIAS, Governed, ListAccess, PageRow

PAGE_POSITION = "page_position"
PAGE_KEYS = "page_k"
SORT_KEY = "page_sort_{}"
ORDER_MODIFIERS = (operators.asc_op, operators.desc_op, operators.nulls_first_op, operators.nulls_last_op)


class PageWindow(NamedTuple):
    page: int
    per_page: int


def list_count(queries: Sequence[Select], model: Governed) -> Select:
    if len(queries) == 1:
        return select(func.count()).select_from(queries[0].subquery())
    ids = union_all(*(query.with_only_columns(_id_column(model)).order_by(None) for query in queries))
    return select(func.count()).select_from(ids.subquery())


def list_page(
    queries: Sequence[Select],
    order: Sequence[ColumnElement],
    model: Governed,
    window: PageWindow,
    access: ListAccess,
) -> Select:
    """Select one page of the arms of a list in the given order."""
    if len(queries) > 1:
        return _page_of_the_union(queries, order, model, window, access)
    if access.verbs is None:
        return queries[0].offset(window.page * window.per_page).limit(window.per_page)
    position = func.row_number().over(order_by=order).label(PAGE_POSITION)
    inner = queries[0].order_by(None).order_by(*order).add_columns(position)
    inner = inner.offset(window.page * window.per_page).limit(window.per_page).subquery(PAGE_ALIAS)
    return select(aliased(model, inner), access.verbs).order_by(inner.c[PAGE_POSITION])


def list_page_rows(result: Sequence[Any | Row[Any]], access: ListAccess) -> list[PageRow]:
    if access.verbs is None:
        return [PageRow(item=item) for item in result]
    return [PageRow(item=row[0], verbs=row[1]) for row in result]


def _id_column(model: Governed) -> Column:
    [column] = model.__table__.primary_key.columns
    return column


def _page_of_the_union(
    queries: Sequence[Select],
    order: Sequence[ColumnElement],
    model: Governed,
    window: PageWindow,
    access: ListAccess,
) -> Select:
    id_column = _id_column(model)
    names = _sort_key_names(order)
    narrow = [
        query.with_only_columns(id_column, *_sort_key_columns(order, names, id_column.name)).order_by(None)
        for query in queries
    ]
    union_order = [_on_the_union(clause, name) for clause, name in zip(order, names, strict=True)]
    ordered = union_all(*narrow).order_by(*union_order)
    keys = ordered.offset(window.page * window.per_page).limit(window.per_page).subquery(PAGE_KEYS)
    position = func.row_number().over(order_by=order).label(PAGE_POSITION)
    rows = select(model, position).select_from(keys).join(model, id_column == keys.c[id_column.name])
    rows = rows.subquery(PAGE_ALIAS)
    columns = [aliased(model, rows)]
    if access.verbs is not None:
        columns.append(access.verbs)
    return select(*columns).order_by(rows.c[PAGE_POSITION])


def _sort_key(clause: ColumnElement) -> ColumnElement:
    while isinstance(clause, UnaryExpression) and clause.modifier in ORDER_MODIFIERS:
        clause = clause.element
    return clause


def _sort_key_names(order: Sequence[ColumnElement]) -> list[str]:
    return [
        key.name if isinstance(key, ColumnClause) else SORT_KEY.format(index)
        for index, key in enumerate(_sort_key(clause) for clause in order)
    ]


def _sort_key_columns(order: Sequence[ColumnElement], names: list[str], id_name: str) -> list[ColumnElement]:
    columns, seen = [], {id_name}
    for clause, name in zip(order, names, strict=True):
        if name in seen:
            continue
        seen.add(name)
        key = _sort_key(clause)
        columns.append(key if isinstance(key, ColumnClause) else key.label(name))
    return columns


def _on_the_union(clause: ColumnElement, name: str) -> ColumnElement:
    key = _sort_key(clause)
    return replacement_traverse(clause, {}, lambda element: literal_column(name) if element is key else None)
