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

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, ClassVar, Final, Protocol

from sqlalchemy import ColumnElement, Table, false, true
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from codemie_acs.repository.relation import PAGE_ALIAS
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry import field_updates, object_operation_names, operation_allowed
from codemie_acs.service.registry.field_rules import field_access
from codemie_acs.vocabulary import ObjectType, TargetKind, Verb

__all__ = [
    "ABILITY_VERBS",
    "NO_HOOK",
    "PAGE_ALIAS",
    "AcsVerbs",
    "Governed",
    "ListAccess",
    "ListHook",
    "ListText",
    "AuthorizeTarget",
    "ContextVerdict",
    "ObjectDecision",
    "ObjectTarget",
    "ObjectVerdict",
    "OwnedTarget",
    "OwnedVerdict",
    "PageReader",
    "PageRow",
    "ProjectTarget",
    "Target",
    "TargetKind",
    "abilities_of",
    "row_verbs",
    "user_abilities",
]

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
class ObjectTarget:
    kind: ClassVar[TargetKind] = TargetKind.OBJECT
    model: Governed
    id: str

    @property
    def refusal_id(self) -> str:
        return self.id


@dataclass(frozen=True)
class OwnedTarget:
    kind: ClassVar[TargetKind] = TargetKind.OWNED
    model: type
    id: str

    @property
    def refusal_id(self) -> str:
        return self.id


@dataclass(frozen=True)
class ProjectTarget:
    kind: ClassVar[TargetKind] = TargetKind.PROJECT
    name: str

    @property
    def refusal_id(self) -> str:
        return self.name


type AuthorizeTarget = ObjectTarget | OwnedTarget | ProjectTarget | None


@dataclass(frozen=True, kw_only=True)
class _Evidence:
    project_key: str | None = None
    xact_id: int | None = None
    snapshot: str | None = None
    decided_at: datetime | None = None


@dataclass(frozen=True)
class OwnedVerdict(_Evidence):
    found: bool
    has_path: bool
    allowed: bool


@dataclass(frozen=True)
class ContextVerdict(_Evidence):
    allowed: bool


@dataclass(frozen=True)
class _ObjectAnswer[T]:
    object: T | None
    found: bool
    verbs: frozenset[Verb]
    allowed: bool = False


@dataclass(frozen=True)
class ObjectVerdict[T](_ObjectAnswer[T], _Evidence):
    pass


@dataclass(frozen=True)
class HeldPermissions:
    permissions: frozenset[str]
    scoped: Mapping[str, frozenset[str]]


@dataclass(frozen=True)
class Capabilities:
    mode: AcsMode
    after_revert: bool
    sync_started: bool
    permissions: tuple[str, ...]
    scoped: tuple[tuple[str, tuple[str, ...]], ...]


@dataclass(frozen=True)
class ObjectDecision[T](_ObjectAnswer[T]):
    mode: AcsMode = field(kw_only=True)
    has_path: bool | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class AcsVerbs:
    verbs: frozenset[Verb]
    operations: Mapping[str, bool] = field(default_factory=dict)
    fields: Mapping[str, str] = field(default_factory=dict)
    publish_missing: list[str] = field(default_factory=list)
    edit_locked: bool = False


@dataclass(frozen=True)
class PageRow:
    item: Any
    verbs: Sequence[str] | None = None
    operations: Mapping[str, bool] | None = None
    fields: Mapping[str, str] | None = None


class PageReader(Protocol):
    def user_abilities(self, rows: Sequence[PageRow]) -> list[list[str]]: ...

    def verbs(self, rows: Sequence[PageRow]) -> list[AcsVerbs]: ...


type ListHook = Callable[[Session], AbstractContextManager[None]]


@contextmanager
def _no_hook(_session: Session) -> Iterator[None]:
    yield


NO_HOOK: Final[ListHook] = _no_hook


@dataclass(frozen=True, eq=False)
class ListAccess:
    arms: tuple[ColumnElement[bool], ...]
    path_term: ColumnElement[bool]
    marketplace_limit: ColumnElement[bool]
    verbs: ColumnElement | None
    operations: ColumnElement | None
    fields: ColumnElement | None
    params: Mapping[str, Any]
    page_reader: PageReader | None
    hook: ListHook

    @classmethod
    def filter_only(cls, filter_: ColumnElement[bool], params: Mapping[str, Any], hook: ListHook) -> ListAccess:
        return cls(
            arms=(filter_,),
            path_term=false(),
            marketplace_limit=true(),
            verbs=None,
            operations=None,
            fields=None,
            params=params,
            page_reader=None,
            hook=hook,
        )


@dataclass(frozen=True, eq=False)
class ListText:
    filter: str
    path_term: str
    marketplace_limit: str
    columns: Mapping[str, str]
    params: Mapping[str, Any]
    page_reader: PageReader | None
    hook: ListHook


def abilities_of(verbs: frozenset[Verb]) -> list[str]:
    if not verbs:
        return []
    return [ability for ability, held in ABILITY_VERBS.items() if ability == READ_ABILITY or held & verbs]


def row_verbs(object_type: ObjectType, verbs: frozenset[Verb]) -> AcsVerbs:
    operations = {name: operation_allowed(object_type, name, verbs) for name in object_operation_names(object_type)}
    fields = {
        projection.field: field_access(
            projection,
            verbs,
            operation_allowed(object_type, update, verbs),
        )
        for projection, update in field_updates(object_type)
    }
    return AcsVerbs(verbs=verbs, operations=operations, fields=fields)


def user_abilities(decision: ObjectDecision) -> list[str]:
    return abilities_of(decision.verbs)
