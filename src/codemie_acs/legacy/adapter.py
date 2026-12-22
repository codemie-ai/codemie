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

from codemie.core.ability import Ability, Action
from codemie.rest_api.security.user import User
from codemie_acs.legacy import assistants
from codemie_acs.service.context import AcsContext
from codemie_acs.service.decision import ABILITY_VERBS, Governed, ListAccess, ObjectVerdict, Target
from codemie_acs.service.facade import AcsFacade
from codemie_acs.service.registry import operation_allowed
from codemie_acs.vocabulary import ObjectType, Verb

ACTION_VERBS: Final[Mapping[Action, frozenset[Verb]]] = MappingProxyType(
    {Action(ability): verbs for ability, verbs in ABILITY_VERBS.items()}
)

LIST_ACCESS: Final[Mapping[ObjectType, Callable[[User], ListAccess]]] = MappingProxyType(
    {ObjectType.ASSISTANT: assistants.list_access}
)


def legacy_verbs(user: User, instance: Any) -> frozenset[Verb]:
    return frozenset().union(*(ACTION_VERBS[action] for action in Ability(user).list(instance)))


class LegacyAdapter(AcsFacade):
    @override
    def check_object(self, context: AcsContext, operation: str, target: Target, model: Governed) -> ObjectVerdict:
        instance = model.find_by_id(target.id)
        if instance is None:
            return ObjectVerdict(object=None, found=False, verbs=frozenset())
        verbs = legacy_verbs(context.effective_subject, instance)
        return ObjectVerdict(
            object=instance, found=True, verbs=verbs, allowed=operation_allowed(target.type, operation, verbs)
        )

    @override
    def list_access(self, context: AcsContext, target_type: ObjectType, operation: str, model: Governed) -> ListAccess:
        return LIST_ACCESS[target_type](context.effective_subject)
