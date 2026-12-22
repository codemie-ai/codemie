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
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, override

from fastapi import Request
from sqlalchemy import ColumnElement, Text, cast, false, true
from sqlalchemy.dialects import postgresql

from codemie.rest_api.security.authentication import finish_authentication
from codemie.rest_api.security.user import User
from codemie_acs.repository.relation import rule_literal
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.context import AcsContext, AcsTime, make_context
from codemie_acs.service.decision import PAGE_ALIAS, ROW_ATTRIBUTE, Governed, ListAccess, ObjectVerdict, Target
from codemie_acs.service.mode import ACTIVATED_MODES
from codemie_acs.service.registry import operation_allowed
from codemie_acs.vocabulary import ObjectType, Verb

DIRECT_CALL_SITE = "direct call"
SEAM_EPOCH = 1


def validate_verbs(values: Iterable[str]) -> frozenset[Verb]:
    return frozenset(Verb(value) for value in values)


def seam_time(mode: AcsMode, after_revert: bool) -> AcsTime:
    first_activating_epoch = SEAM_EPOCH if mode in ACTIVATED_MODES or after_revert else None
    return AcsTime(mode, SEAM_EPOCH, first_activating_epoch)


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
        verbs = self._verbs()
        return ObjectVerdict(
            object=found, found=True, verbs=verbs, allowed=operation_allowed(target.type, operation, verbs)
        )

    @override
    def list_access(self, context: AcsContext, target_type: ObjectType, operation: str, model: Governed) -> ListAccess:
        allowed = operation_allowed(target_type, operation, self._verbs())
        return ListAccess(
            filter=true() if allowed else false(),
            path_term=false(),
            verbs=self._verb_column() if self.mode in ACTIVATED_MODES else None,
            params={},
            page_alias=PAGE_ALIAS,
            row_attribute=ROW_ATTRIBUTE,
            external_user_limit=self.mode not in ACTIVATED_MODES,
        )

    def _verbs(self) -> frozenset[Verb]:
        if self.verbs is not None:
            return self.verbs
        return frozenset(Verb) if self.verdict else frozenset()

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
