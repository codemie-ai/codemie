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
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any, NamedTuple

from sqlalchemy import ColumnElement, FromClause, TableClause, or_
from sqlalchemy.sql.util import ClauseAdapter

from codemie_acs.repository import relation


class RawList(NamedTuple):
    filter: str
    path_term: str
    columns: Mapping[str, str]


class RawAccess(NamedTuple):
    filter: str
    path_term: str
    marketplace_limit: str
    params: tuple[Mapping[str, Any], ...]


@functools.cache
def page_row(table: TableClause) -> FromClause:
    return table.alias(relation.PAGE_ALIAS)


def raw_list(
    arms: tuple[ColumnElement[bool], ...],
    path_term: ColumnElement[bool],
    columns: Mapping[str, ColumnElement],
    row: FromClause | None,
) -> RawList:
    texts = {name: relation.named_text(column)[0] for name, column in columns.items()}
    filter_text = relation.named_filter_text(arms, row)[0]
    return RawList(filter_text, relation.named_filter_text((path_term,), row)[0], MappingProxyType(texts))


def raw_access(
    arms: Sequence[ColumnElement[bool]],
    path_term: ColumnElement[bool],
    marketplace_limit: ColumnElement[bool],
    table: TableClause,
) -> RawAccess:
    row = page_row(table)
    on_row = ClauseAdapter(row).traverse
    texts = [
        relation.named_filter_text((relation.with_bind_prefix(on_row(expression), prefix),), row)
        for expression, prefix in (
            (or_(*arms), "acs_filter_"),
            (path_term, "acs_path_"),
            (marketplace_limit, "acs_limit_"),
        )
    ]
    return RawAccess(*(text for text, _ in texts), tuple(MappingProxyType(bound) for _, bound in texts))
