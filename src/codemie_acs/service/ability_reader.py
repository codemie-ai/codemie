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
from collections.abc import Callable, Iterable, Sequence
from enum import Enum
from typing import Any, Protocol

from codemie_acs.service.decision import ABILITY_VERBS, AcsVerbs, Governed, PageRow, row_verbs
from codemie_acs.service.errors import NoCheckError
from codemie_acs.service.registry import registration_for
from codemie_acs.vocabulary import Verb


class ItemActions(Protocol):
    def list(self, instance: Any) -> Iterable[Enum]: ...


def ability_verbs(abilities: Iterable[str]) -> frozenset[Verb]:
    return frozenset().union(*(ABILITY_VERBS[ability] for ability in abilities))


class AbilityPageReader:
    def __init__(self, model: Governed, actions: Callable[[], ItemActions]) -> None:
        self._model = model
        self._make_actions = actions

    @functools.cached_property
    def _actions(self) -> ItemActions:
        return self._make_actions()

    def user_abilities(self, rows: Sequence[PageRow]) -> list[list[str]]:
        return [[action.value for action in self._actions.list(row.item)] for row in rows]

    def verbs(self, rows: Sequence[PageRow]) -> list[AcsVerbs]:
        registration = registration_for(self._model)
        if registration is None:
            raise NoCheckError(f"no registration for {self._model.__name__}")
        return [row_verbs(registration.type, ability_verbs(abilities)) for abilities in self.user_abilities(rows)]
