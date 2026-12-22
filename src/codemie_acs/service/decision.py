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

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Final, Protocol

from sqlalchemy import ColumnElement, Table
from sqlalchemy.sql import Select

from codemie_acs.repository.relation import PAGE_ALIAS
from codemie_acs.service.mode import AcsMode
from codemie_acs.vocabulary import ObjectType, Verb

__all__ = [
    "ABILITY_VERBS",
    "PAGE_ALIAS",
    "ROW_ATTRIBUTE",
    "Governed",
    "ListAccess",
    "ObjectDecision",
    "ObjectVerdict",
    "Target",
    "user_abilities",
]

ROW_ATTRIBUTE = "_acs_verbs"
READ_ABILITY = "read"

ABILITY_VERBS: Final[Mapping[str, frozenset[Verb]]] = MappingProxyType(
    {
        READ_ABILITY: frozenset({Verb.VIEW, Verb.USE}),
        "write": frozenset({Verb.EDIT}),
        "delete": frozenset({Verb.MANAGE}),
    }
)


class Governed[T](Protocol):
    __table__: Table

    def find_by_id(self, id_: str) -> T | None: ...

    def lookup_select(self, id_: str | ColumnElement[str], *, id_column: str = "id") -> Select: ...

    def lookup_row(self, row: Sequence[Any]) -> T: ...


@dataclass(frozen=True)
class Target:
    type: ObjectType
    id: str
    id_column: str = "id"


@dataclass(frozen=True)
class ObjectVerdict[T]:
    object: T | None
    found: bool
    verbs: frozenset[Verb]
    allowed: bool = False


@dataclass(frozen=True)
class ObjectDecision[T](ObjectVerdict[T]):
    mode: AcsMode = field(kw_only=True)


@dataclass(frozen=True)
class ListAccess:
    filter: ColumnElement[bool]
    path_term: ColumnElement[bool]
    verbs: ColumnElement | None
    params: Mapping[str, Any]
    page_alias: str
    row_attribute: str
    external_user_limit: bool


def user_abilities(decision: ObjectDecision) -> list[str]:
    if not decision.verbs:
        return []
    return [ability for ability, verbs in ABILITY_VERBS.items() if ability == READ_ABILITY or verbs & decision.verbs]
