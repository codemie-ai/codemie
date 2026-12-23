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

import itertools
from collections.abc import Sequence
from typing import Any

from sqlalchemy import BindParameter, ClauseElement, ColumnElement, Compiled, FromClause, literal_column, or_, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import Dialect
from sqlalchemy.sql import visitors


FILTER_TEXT_HEAD = "SELECT 1 "
FILTER_TEXT_SEPARATOR = "\nWHERE "


class NotAFilterTextError(ValueError):
    pass


def sql_text(element: ClauseElement) -> str:
    return str(element.compile(dialect=postgresql.dialect()))


def _bound_values(compiled: Compiled, dialect: Dialect) -> dict[str, Any]:
    values = {}
    for name, value in compiled.params.items():
        bind = compiled.binds.get(name, compiled.binds.get(name.rsplit("_", 1)[0]))
        processor = None if bind is None else bind.type.dialect_impl(dialect).bind_processor(dialect)
        values[name] = value if processor is None or value is None else processor(value)
    return values


def named_text(element: ClauseElement) -> tuple[str, dict[str, Any]]:
    dialect = postgresql.dialect(paramstyle="named")
    compiled = element.compile(dialect=dialect, compile_kwargs={"render_postcompile": True})
    return str(compiled), _bound_values(compiled, dialect)


def with_bind_prefix[E: ClauseElement](element: E, prefix: str) -> E:
    counter = itertools.count(1)

    def rename(bind: BindParameter) -> None:
        if bind.unique:
            bind.key = f"{prefix}{next(counter)}"

    return visitors.cloned_traverse(element, {}, {"bindparam": rename})


def named_filter_text(arms: Sequence[ColumnElement[bool]], row: FromClause | None = None) -> tuple[str, dict[str, Any]]:
    page = select(literal_column("1")).where(or_(*arms))
    text, params = named_text(page if row is None else page.select_from(row))
    head, separator, filter_text = text.partition(FILTER_TEXT_SEPARATOR)
    if not separator or not head.startswith(FILTER_TEXT_HEAD) or "(" in head:
        raise NotAFilterTextError(head)
    return f"({filter_text})", params


def arm_text(arm: ColumnElement[bool], id_column: ColumnElement[str]) -> str:
    return sql_text(select(id_column).where(arm))
