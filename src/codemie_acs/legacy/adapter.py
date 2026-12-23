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

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any, Final, override

from codemie.core.ability import Ability
from codemie.rest_api.security.user import User
from codemie.service.assistant.list_access import default_list_access
from codemie_acs.legacy import capabilities
from codemie_acs.legacy.checks import LEGACY_CONTEXT_CHECKS, LEGACY_OWNED_CHECKS, ContextCheck, OwnedCheck
from codemie_acs.service.context import AcsContext
from codemie_acs.service.decision import (
    ContextVerdict,
    Governed,
    HeldPermissions,
    ListAccess,
    ListText,
    ObjectVerdict,
    OwnedTarget,
    OwnedVerdict,
    Target,
)
from codemie_acs.service import statements
from codemie_acs.service.ability_reader import ability_verbs
from codemie_acs.service.errors import NoCheckError
from codemie_acs.service.facade import AcsFacade
from codemie_acs.service.registry.entries import OperationKey, OwnedClassEntry
from codemie_acs.service.registry import ADMIN_LIST_TYPES, operation_allowed, operation_class, system_authority
from codemie_acs.vocabulary import ObjectType, PermissionClass, SubjectType, Verb

LIST_ACCESS: Final[Mapping[ObjectType, Callable[[User], ListAccess]]] = MappingProxyType(
    {ObjectType.ASSISTANT: default_list_access}
)


def legacy_verbs(user: User, instance: Any) -> frozenset[Verb]:
    return ability_verbs(action.value for action in Ability(user).list(instance))


class LegacyAdapter(AcsFacade):
    def __init__(
        self,
        context_checks: Mapping[str, ContextCheck] = LEGACY_CONTEXT_CHECKS,
        owned_checks: Mapping[str, OwnedCheck] = LEGACY_OWNED_CHECKS,
    ) -> None:
        self._context_checks = context_checks
        self._owned_checks = owned_checks

    @staticmethod
    def _entry[C](checks: Mapping[str, C], operation: str) -> C:
        entry = checks.get(operation)
        if entry is None:
            raise NoCheckError(f"no legacy check for {operation}")
        return entry

    @staticmethod
    def _allowed_without_user(context: AcsContext, key: OperationKey) -> bool:
        subject = context.effective_subject
        if subject.type is SubjectType.ANONYMOUS:
            return operation_class(key.name, key.type) is PermissionClass.ANONYMOUS
        if subject.type is SubjectType.SYSTEM:
            authority = system_authority(subject.id)
            return authority is not None and key in authority.operations
        return False

    @override
    def check_object(self, context: AcsContext, operation: str, target: Target, model: Governed) -> ObjectVerdict:
        instance = model.find_by_id(target.id)
        if instance is None:
            return ObjectVerdict(object=None, found=False, verbs=frozenset())
        if context.effective_subject.user is None:
            allowed = self._allowed_without_user(context, OperationKey(operation, target.type))
            return ObjectVerdict(object=instance, found=True, verbs=frozenset(), allowed=allowed)
        verbs = legacy_verbs(context.effective_subject.user, instance)
        return ObjectVerdict(
            object=instance, found=True, verbs=verbs, allowed=operation_allowed(target.type, operation, verbs)
        )

    @override
    def check_context(self, context: AcsContext, operation: str, project_name: str | None) -> ContextVerdict:
        if context.effective_subject.user is None:
            return ContextVerdict(self._allowed_without_user(context, OperationKey(operation, None)))
        check = self._entry(self._context_checks, operation)
        return ContextVerdict(bool(check(context.effective_subject.user, project_name)))

    @override
    def check_owned(
        self, context: AcsContext, operation: str, target: OwnedTarget, owned: OwnedClassEntry
    ) -> OwnedVerdict:
        user = context.effective_subject.user
        entry = None if user is None else self._entry(self._owned_checks, operation)
        find_by_id = getattr(target.model, "find_by_id", None)
        if find_by_id is None:
            raise NoCheckError(f"{target.model.__name__} has no record lookup")
        instance = find_by_id(target.id)
        if instance is None:
            return OwnedVerdict(found=False, has_path=False, allowed=False)
        if entry is None:
            allowed = self._allowed_without_user(context, OperationKey(operation, owned.host_type))
            return OwnedVerdict(found=True, has_path=False, allowed=allowed)
        allowed = bool(entry(user, instance))
        return OwnedVerdict(found=True, has_path=allowed, allowed=allowed)

    @override
    def list_access(
        self, context: AcsContext, target: ObjectType | OwnedClassEntry, operation: str, model: Governed
    ) -> ListAccess:
        build = LIST_ACCESS.get(target) if isinstance(target, ObjectType) else None
        if build is None or operation in ADMIN_LIST_TYPES:
            raise NoCheckError(f"no legacy list filter for {operation}")
        return build(context.effective_subject.user)

    @override
    def list_text(
        self, context: AcsContext, target: ObjectType | OwnedClassEntry, operation: str, model: Governed
    ) -> ListText:
        return statements.access_text(self.list_access(context, target, operation, model), model.__table__)

    @override
    def held_permissions(self, context: AcsContext, project_name: str | None) -> HeldPermissions:
        return capabilities.held_permissions(context.effective_subject.user, project_name)
