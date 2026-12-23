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

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from typing import NamedTuple

from codemie_acs.service.registry.entries import OperationKey
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import (
    Grade,
    ObjectType,
    OperationVerb,
    OverrideEffect,
    PermissionClass,
    PrincipalKind,
    Verb,
)

NO_VERBS: frozenset[Verb] = frozenset()
GRADE_VERBS = {
    Grade.VIEW: {Verb.VIEW},
    Grade.USE: {Verb.USE},
    Grade.VIEW_USE: {Verb.VIEW, Verb.USE},
    Grade.EDIT: {Verb.VIEW, Verb.USE, Verb.EDIT},
    Grade.MANAGE: {Verb.VIEW, Verb.USE, Verb.EDIT, Verb.MANAGE},
}
PLATFORM_ONLY = {PermissionClass.PLATFORM, PermissionClass.CONVERSATION_ADMIN}
PERMISSIONS = {entry.code: entry for entry in SHIPPED_REGISTRY.permissions}
USE_IMPLIES_VIEW = {entry.type for entry in SHIPPED_REGISTRY.type_rules if entry.use_implies_view}


class Subject(NamedTuple):
    active: bool = True
    external: bool = False


class Project(NamedTuple):
    name: str
    live: bool = True


class Assignment(NamedTuple):
    subject: str
    role: str
    project: int | None


class Override(NamedTuple):
    subject: str
    permission: str
    effect: OverrideEffect
    expires_at: datetime | None
    revoked_at: datetime | None


class Grant(NamedTuple):
    kind: PrincipalKind
    user: str | None
    grade: Grade


class GovernedObject(NamedTuple):
    type: ObjectType
    id: str
    project: int | None
    owner: str
    grants: tuple[Grant, ...]


class Operation(NamedTuple):
    permission: str
    verb: OperationVerb | None


@dataclass(frozen=True)
class World:
    now: datetime
    subjects: Mapping[str, Subject]
    projects: Mapping[int, Project]
    members: frozenset[tuple[str, int]]
    roles: Mapping[str, frozenset[str]]
    assignments: tuple[Assignment, ...]
    overrides: tuple[Override, ...]
    objects: tuple[GovernedObject, ...]
    operations: Mapping[OperationKey, Operation]

    def is_live(self, project: int | None) -> bool:
        return project is None or self.projects[project].live


def verbs_of(grade: Grade, target_type: ObjectType) -> set[Verb]:
    verbs = GRADE_VERBS[grade]
    return verbs | {Verb.VIEW} if grade is Grade.USE and target_type in USE_IMPLIES_VIEW else verbs


def satisfies(verbs: frozenset[Verb], needed: OperationVerb | None) -> bool:
    if needed is OperationVerb.ANY:
        return bool(verbs)
    return needed is not None and Verb(needed.value) in verbs


@dataclass(frozen=True)
class AccessRule:
    world: World
    subject: str

    @cached_property
    def _overrides(self) -> dict[OverrideEffect, set[str]]:
        codes: dict[OverrideEffect, set[str]] = {OverrideEffect.GRANT: set(), OverrideEffect.DENY: set()}
        for item in self.world.overrides:
            expired = item.expires_at is not None and item.expires_at < self.world.now
            if item.subject == self.subject and item.revoked_at is None and not expired:
                codes[item.effect].add(item.permission)
        return codes

    def held(self, project: int | None) -> set[str]:
        if not self.world.subjects[self.subject].active:
            return set()
        codes = set(self._overrides[OverrideEffect.GRANT])
        for item in self.world.assignments:
            if item.subject != self.subject:
                continue
            role = self.world.roles[item.role]
            if item.project is None:
                codes |= role
            elif item.project == project and self.world.is_live(project):
                codes |= {code for code in role if PERMISSIONS[code].permission_class not in PLATFORM_ONLY}
        return codes - self._overrides[OverrideEffect.DENY]

    def _is_denied(self, code: str) -> bool:
        return not self._overrides[OverrideEffect.DENY].isdisjoint({code, PERMISSIONS[code].parent_code})

    def _holds(self, code: str, project: int | None) -> bool:
        parent = PERMISSIONS[code].parent_code
        return {code, parent} - {None} <= self.held(project)

    def _counts_as_member(self, project: int | None) -> bool:
        return (self.subject, project) in self.world.members or any(
            PERMISSIONS[code].member_part for code in self.held(project)
        )

    def _receives(self, grant: Grant, project: int | None) -> bool:
        if grant.kind is PrincipalKind.USER:
            return grant.user == self.subject and not self.world.subjects[self.subject].external
        return grant.kind is PrincipalKind.EVERYONE or (self.subject, project) in self.world.members

    def shared_verbs(self, target: GovernedObject) -> frozenset[Verb]:
        if not self.world.subjects[self.subject].active or not self.world.is_live(target.project):
            return NO_VERBS
        grades = [grant.grade for grant in target.grants if self._receives(grant, target.project)]
        if target.owner == self.subject:
            grades.append(Grade.MANAGE)
        return NO_VERBS.union(*(verbs_of(grade, target.type) for grade in grades))

    def any_verbs(self, target: GovernedObject) -> frozenset[Verb]:
        if target.project is None or not self.world.is_live(target.project):
            return NO_VERBS
        held = [PERMISSIONS[code] for code in self.held(target.project)]
        grades = [Grade(entry.verb.value) for entry in held if entry.type is target.type]
        return NO_VERBS.union(*(verbs_of(grade, target.type) for grade in grades))

    def verbs(self, target: GovernedObject) -> frozenset[Verb]:
        return self.shared_verbs(target) | self.any_verbs(target)

    def allows(self, operation: Operation, project: int | None) -> bool:
        code = operation.permission
        match PERMISSIONS[code].permission_class:
            case PermissionClass.PLATFORM | PermissionClass.CONVERSATION_ADMIN:
                rule = self._holds(code, None)
            case PermissionClass.PROJECT:
                rule = self._holds(code, project) and self._counts_as_member(project)
            case PermissionClass.PROJECT_NO_MEMBER_RULE:
                rule = self._holds(code, project)
            case PermissionClass.ADMIN_SCOPE:
                rule = PERMISSIONS[code].type is None and self._holds(code, project)
            case _:
                rule = False
        return rule and not self._is_denied(code)

    def allows_on(self, operation: Operation, target: GovernedObject) -> bool:
        code, project = operation.permission, target.project
        permission = PERMISSIONS[code]
        if not self.world.is_live(project) or self._is_denied(code):
            return False
        if permission.permission_class is PermissionClass.OBJECT:
            shared = self._holds(code, project) and satisfies(self.shared_verbs(target), operation.verb)
            return shared or satisfies(self.any_verbs(target), operation.verb)
        if permission.type is target.type:
            verbs = frozenset(verbs_of(Grade(permission.verb.value), target.type))
            return self._holds(code, project) and satisfies(verbs, operation.verb)
        return self.allows(operation, project)
