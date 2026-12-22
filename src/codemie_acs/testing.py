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
import inspect
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, override

from fastapi import Request
from sqlalchemy import ColumnElement, Text, cast, false, literal_column, true
from sqlalchemy.dialects import postgresql

from codemie.rest_api.security.authentication import finish_authentication
from codemie.rest_api.security.user import User
from codemie_acs.legacy.adapter import LIST_ACCESS
from codemie_acs.repository.relation import rule_literal
from codemie_acs.repository.row_values import json_object_expression
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade, statements
from codemie_acs.service.context import AcsContext, AcsTime, make_context
from codemie_acs.service.decision import (
    NO_HOOK,
    AcsVerbs,
    Governed,
    ListAccess,
    HeldPermissions,
    ListText,
    ObjectVerdict,
    OwnedTarget,
    OwnedVerdict,
    PageRow,
    Target,
    abilities_of,
    row_verbs,
)
from codemie_acs.service.errors import NoCheckError
from codemie_acs.service.mode import ACTIVATED_MODES
from codemie_acs.service.registry import ADMIN_LIST_TYPES, operation_allowed, operation_verb, shipped_registry
from codemie_acs.service.registry.entries import OwnedClassEntry
from codemie_acs.vocabulary import FieldAccess, ObjectType, Verb

DIRECT_CALL_SITE = "direct call"
SEAM_EPOCH = 1
SEAM_SYNC_STARTED_AT = datetime(2026, 1, 1, tzinfo=UTC)


def validate_verbs(values: Iterable[str]) -> frozenset[Verb]:
    return frozenset(Verb(value) for value in values)


def seam_time(mode: AcsMode, after_revert: bool) -> AcsTime:
    first_activating_epoch = SEAM_EPOCH if mode in ACTIVATED_MODES or after_revert else None
    sync_started_at = SEAM_SYNC_STARTED_AT if mode is not AcsMode.LEGACY or after_revert else None
    return AcsTime(mode, SEAM_EPOCH, first_activating_epoch, sync_started_at)


def _constant(value: bool) -> ColumnElement[bool]:
    return true() if value else false()


def _filter_only_access(allowed: bool) -> ListAccess:
    return ListAccess.filter_only(_constant(allowed), {}, NO_HOOK)


class SeamPageReader:
    def __init__(self, verbs: frozenset[Verb], object_type: ObjectType) -> None:
        self._verbs = verbs
        self._type = object_type

    def user_abilities(self, rows: Sequence[PageRow]) -> list[list[str]]:
        return [abilities_of(self._verbs) for _row in rows]

    def verbs(self, rows: Sequence[PageRow]) -> list[AcsVerbs]:
        return [row_verbs(self._type, self._verbs) for _row in rows]


@dataclass(frozen=True)
class AcsSeam(facade.Seam):
    verdict: bool
    verbs: frozenset[Verb] | None
    mode: AcsMode
    after_revert: bool

    def context(self, user: User) -> AcsContext:
        context = make_context(user, None)
        context.time.get_or_fill(self.time)
        return context

    @override
    def time(self) -> AcsTime:
        return seam_time(self.mode, self.after_revert)

    @override
    def check_object(self, context: AcsContext, operation: str, target: Target, model: Governed) -> ObjectVerdict:
        found = model.find_by_id(target.id)
        if found is None:
            return ObjectVerdict(object=None, found=False, verbs=frozenset())
        allowed = self._allows(target.type, operation)
        kept = found if allowed or self.mode not in ACTIVATED_MODES else None
        return ObjectVerdict(object=kept, found=True, verbs=self._verbs(), allowed=allowed)

    @override
    def check_context(self, context: AcsContext, operation: str, project_name: str | None) -> bool:
        return self.verdict

    @override
    def held_permissions(self, context: AcsContext, project_name: str | None) -> HeldPermissions:
        if not self.verdict:
            return HeldPermissions(frozenset(), {})
        return HeldPermissions(frozenset(entry.code for entry in shipped_registry().permissions), {})

    @override
    def check_owned(
        self, context: AcsContext, operation: str, target: OwnedTarget, owned: OwnedClassEntry
    ) -> OwnedVerdict:
        find_by_id = getattr(target.model, "find_by_id", None)
        if find_by_id is None:
            raise NoCheckError(facade.NO_SEAM_RULE)
        if find_by_id(target.id) is None:
            return OwnedVerdict(found=False, has_path=False, allowed=False)
        return OwnedVerdict(found=True, has_path=bool(self._verbs()), allowed=self._allows(owned.host_type, operation))

    @override
    def list_access(
        self, context: AcsContext, target: ObjectType | OwnedClassEntry, operation: str, model: Governed
    ) -> ListAccess:
        if isinstance(target, OwnedClassEntry):
            return _filter_only_access(self._allows(target.host_type, operation))
        if operation in ADMIN_LIST_TYPES:
            return _filter_only_access(self._allows(target, operation))
        activated = self.mode in ACTIVATED_MODES
        return ListAccess(
            arms=(_constant(self._allows(target, operation)),),
            path_term=false(),
            marketplace_limit=true() if activated else self._legacy_marketplace_limit(context, target),
            verbs=self._verb_column() if activated else None,
            operations=self._operations_column(target) if activated else None,
            fields=self._fields_column(target) if activated else None,
            params={},
            page_reader=SeamPageReader(self._verbs(), target),
            hook=NO_HOOK,
        )

    @override
    def list_text(
        self, context: AcsContext, target: ObjectType | OwnedClassEntry, operation: str, model: Governed
    ) -> ListText:
        return statements.access_text(self.list_access(context, target, operation, model), model.__table__)

    @staticmethod
    def _legacy_marketplace_limit(context: AcsContext, target_type: ObjectType) -> ColumnElement[bool]:
        build = LIST_ACCESS.get(target_type)
        if build is None:
            raise NoCheckError(f"no legacy list filter for {target_type}")
        return build(context.effective_subject.user).marketplace_limit

    def _allows(self, target_type: ObjectType | None, operation: str) -> bool:
        verbs = self._verbs()
        if target_type is None or operation_verb(target_type, operation) is None:
            return bool(verbs)
        return operation_allowed(target_type, operation, verbs)

    def _verbs(self) -> frozenset[Verb]:
        if self.verbs is not None:
            return self.verbs
        return frozenset(Verb) if self.verdict else frozenset()

    def _operations_column(self, target_type: ObjectType) -> ColumnElement:
        row = row_verbs(target_type, self._verbs())
        return json_object_expression([(name, _constant(allowed)) for name, allowed in row.operations.items()])

    def _fields_column(self, target_type: ObjectType) -> ColumnElement:
        row = row_verbs(target_type, self._verbs())
        return json_object_expression(
            [(name, literal_column(f"'{FieldAccess(access).value}'", Text)) for name, access in row.fields.items()]
        )

    def _verb_column(self) -> ColumnElement:
        held = self._verbs()
        names = [rule_literal(verb.name) for verb in Verb if verb in held]
        return cast(postgresql.array(names), postgresql.ARRAY(Text))


class AcsSeamScope:
    def __init__(self, seam: AcsSeam) -> None:
        self._seam = seam
        self._previous: list[facade.Seam | None] = []

    def __enter__(self) -> AcsSeam:
        self._previous.append(facade.active_seam)
        facade.active_seam = self._seam
        return self._seam

    def __exit__(self, *exc_info: object) -> None:
        facade.active_seam = self._previous.pop()

    def __call__[**P, R](self, test: Callable[P, R]) -> Callable[P, R]:
        if inspect.iscoroutinefunction(test):

            @functools.wraps(test)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> Any:
                with self:
                    return await test(*args, **kwargs)

            return async_wrapper

        @functools.wraps(test)
        def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            with self:
                return test(*args, **kwargs)

        return wrapper


def acs_seam(
    *,
    verdict: bool = True,
    verbs: Iterable[str] | None = None,
    mode: AcsMode = AcsMode.LEGACY,
    after_revert: bool = False,
) -> AcsSeamScope:
    return AcsSeamScope(
        AcsSeam(
            verdict=verdict,
            verbs=None if verbs is None else validate_verbs(verbs),
            mode=mode,
            after_revert=after_revert,
        )
    )


def authenticate_as(user: User) -> Callable[[Request], Awaitable[User]]:
    async def dependency(request: Request) -> User:  # NOSONAR(S7503) - keeps the request context on the event loop
        return finish_authentication(request, user)

    return dependency


def seam_list_access(user: User, model: Governed, operation: str) -> ListAccess:
    return facade.visible(make_context(user, None), operation, DIRECT_CALL_SITE, model=model)
