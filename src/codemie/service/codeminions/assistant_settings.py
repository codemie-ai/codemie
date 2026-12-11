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

"""The setting check of a CodeMinion save: every id it names must be a setting the saver may use in its project.

The rule is the credential releaser's (`setting_access_cause`), applied once per id for the saver in the project the
assistant will be in after the save. An unknown id and an unusable one get the same 422, naming the list and index.
Two usable settings at one gateway address prefix get the 422 of `prefix_conflict_error`, which the session start
raises too. A setting on a public host (customer config `public_host_groups`) is kept but logged: the public host
reserves its whole host, so the gateway never reaches that setting there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import status
from sqlmodel import Session, select

from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.codeminion_config import CodeMinionConfig
from codemie.rest_api.models.settings import Settings
from codemie.service.codeminions.gateway_served import gateway_refusal
from codemie.service.integration_credentials.resolver import IntegrationResolver, ResolvedIntegration
from codemie.service.integration_credentials.setting_access import setting_access_cause
from codemie.service.integration_gateway.callers import AllowedIntegration, Principal
from codemie.service.integration_gateway.candidates import Candidate, Conflict, candidates_of, find_conflict, host_under
from codemie.service.integration_gateway.public_hosts import customer_public_hosts
from codemie.service.user.user_by_id_loader import load_user_by_id

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from codemie.rest_api.security.user import User


def _named_ids(config: CodeMinionConfig) -> list[tuple[str, int, str]]:
    """(list name, index, setting id) for every id the config names, `integrations` first."""
    named = [("integrations", index, setting_id) for index, setting_id in enumerate(config.integrations)]
    named += [
        ("setup_integrations", index, setting_id) for index, setting_id in enumerate(config.setup_integrations or [])
    ]
    return named


def _refuse(field: str, index: int) -> ExtendedHTTPException:
    location = f"codeminion.{field}[{index}]"
    return ExtendedHTTPException(
        code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        message=f"{location}: unknown or unusable integration setting",
        details=f"{location} must name an integration setting you can use in the assistant's project.",
        help="Pick one of your own integrations or one of the assistant's project.",
    )


def prefix_conflict_error(conflict: Conflict, labels: Mapping[str, str] | None = None) -> ExtendedHTTPException:
    """The 422 of a gateway address claimed twice, shared by the save check and the session start.

    `labels` maps a setting id to the name the message shows; a name it does not hold stays as is.
    """
    names = labels or {}
    first, second = (names.get(name, name) for name in (conflict.first, conflict.second))
    return ExtendedHTTPException(
        code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        message=f"Integration settings {first!r} and {second!r} share the gateway address {conflict.address!r}",
        details="Each integration must own its gateway address.",
        help="Keep one of the two settings.",
    )


def check_gateway_prefixes(settings: Iterable[Settings]) -> None:
    """Raise `prefix_conflict_error` when two of the settings share an address.

    The settings are the rows already loaded, each once, whose access the caller decided; one the
    `IntegrationResolver` no-secret step refuses, or one the gateway never serves (`gateway_refusal`), has no address.
    The error names a setting by its alias, by its id when it has none.
    """
    resolver = IntegrationResolver()
    labels: dict[str, str] = {}
    resolved: list[ResolvedIntegration] = []
    for setting in settings:
        labels[str(setting.id)] = setting.alias or str(setting.id)
        integration = resolver.resolve_row(str(setting.id), setting)
        if isinstance(integration, ResolvedIntegration) and gateway_refusal(integration.api) is None:
            resolved.append(integration)
    check_resolved_prefixes(resolved, labels)


def check_resolved_prefixes(resolved: Iterable[ResolvedIntegration], labels: Mapping[str, str]) -> None:
    """Raise `prefix_conflict_error` when two resolved integrations share an address: each has a candidate per origin of
    `api.upstream()` (primary at its base path, then each extra).

    A candidate on a public host of the customer config (read on every call, no cache) is no conflict: the public host
    wins its whole host, and the setting is logged as unreachable there. `labels` maps a setting id to the name the
    error shows.
    """
    candidates: list[Candidate] = []
    for integration in resolved:
        candidates.extend(candidates_of(AllowedIntegration(integration.setting_id, integration.api)))
    public = customer_public_hosts().all_hosts()
    for candidate in candidates:
        host = host_under(candidate.prefix, public)
        if host is not None:
            logger.warning(
                f"Integration gateway address on a public host, the setting is not reached there: "
                f"setting={candidate.owner.setting_id} host={host}"
            )
    conflict = find_conflict(candidates)
    if conflict is not None:
        logger.info(
            f"Integration gateway address claimed twice: first={conflict.first} second={conflict.second} "
            f"address={conflict.address}"
        )
        raise prefix_conflict_error(conflict, labels)


def check_codeminion_settings(db: Session, config: CodeMinionConfig, user: User, project: str | None) -> None:
    """Raise the 422 for the first id `user` may not use in `project`: one settings query, one user load. Then the
    422 for two of them at one gateway address. Blocking."""
    named = _named_ids(config)
    if not named:
        return
    ids = {setting_id for _field, _index, setting_id in named}
    settings = {setting.id: setting for setting in db.exec(select(Settings).where(Settings.id.in_(ids))).all()}
    principal = Principal(user.id, project)
    saver = load_user_by_id(db, user.id).user
    for field, index, setting_id in named:
        setting = settings.get(setting_id)
        cause: str | None
        if setting is None:
            cause = "missing_setting"
        elif saver is None:
            cause = "no_user"
        else:
            cause = None
        if cause is None:
            cause = setting_access_cause(db, setting, principal, saver)
        if cause is not None:
            logger.info(f"CodeMinion setting refused: field={field} index={index} cause={cause}")
            raise _refuse(field, index)
    check_gateway_prefixes(settings[setting_id] for setting_id in dict.fromkeys(sid for _f, _i, sid in named))
