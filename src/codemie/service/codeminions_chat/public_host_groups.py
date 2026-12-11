# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""The public host groups the CodeMinion form offers, and the ones a CodeMinion references that are gone."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from codemie.configs.public_hosts import PublicHostGroup
from codemie.core.ability import Ability, Action
from codemie.rest_api.models.assistant import Assistant, AssistantType
from codemie.rest_api.models.public_host_groups import PublicHostGroupView

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User


def configured_groups() -> list[PublicHostGroup]:
    """The current groups, re-read from the customer config without a restart (file: within 30 s of an edit;
    admin form value: within the 60 s snapshot refresh)."""
    from codemie.configs.customer_config import public_host_groups_reader

    return public_host_groups_reader.current()


def group_views(groups: Sequence[PublicHostGroup], referenced: Sequence[str] = ()) -> list[PublicHostGroupView]:
    """Every configured group (`available`), in config order, then each referenced id the config does not hold, once,
    in reference order (`available` False, labelled by its id, no hosts)."""
    views = [PublicHostGroupView(id=g.id, label=g.label, hosts=list(g.hosts), available=True) for g in groups]
    known = {group.id for group in groups}
    for group_id in dict.fromkeys(referenced):
        if group_id not in known:
            views.append(PublicHostGroupView(id=group_id, label=group_id, hosts=[], available=False))
    return views


def referenced_ids(assistant: Any) -> list[str]:
    """The public host group ids a CodeMinion's config names: setup's, then work's."""
    config = getattr(assistant, "codeminion", None)
    if config is None:
        return []
    return [*config.public_hosts.setup, *config.public_hosts.work]


def public_host_group_views(
    user: User,
    assistant_id: str | None = None,
    *,
    assistants: Callable[[str], Any] | None = None,
    groups: Callable[[], list[PublicHostGroup]] | None = None,
) -> list[PublicHostGroupView] | None:
    """The form's groups; with `assistant_id`, also that CodeMinion's references the config no longer holds. None when
    the assistant is missing, not a CodeMinion, or not readable by `user` (the route answers 404). `assistants` and
    `groups` default to the assistant store and the customer config."""
    referenced: list[str] = []
    if assistant_id is not None:
        assistant = (assistants or Assistant.find_by_id)(assistant_id)
        if (
            assistant is None
            or assistant.type != AssistantType.CODEMINION
            or not Ability(user).can(Action.READ, assistant)
        ):
            return None
        referenced = referenced_ids(assistant)
    return group_views((groups or configured_groups)(), referenced)
