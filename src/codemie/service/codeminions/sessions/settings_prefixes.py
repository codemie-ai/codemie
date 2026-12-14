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

"""The session start's prefix-conflict check over the session's settings (EPMCDME-18543).

It exists only for the start-time 422: two usable settings of the session (any phase) that share a gateway address
raise the 422 of ``prefix_conflict_error``, the same one the save check raises. Nothing else is read or returned here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from sqlmodel import select

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.rest_api.models.settings import Settings
from codemie.service.codeminions.assistant_settings import check_resolved_prefixes
from codemie.service.codeminions.gateway_served import gateway_refusal
from codemie.service.integration_credentials.resolver import IntegrationResolver, ResolvedIntegration
from codemie.service.integration_gateway.callers import Principal
from codemie.service.user.user_by_id_loader import load_user_by_id
from codemie_integrations.values import Refusal

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

__all__ = ["check_session_prefixes"]
_PHASES = ("setup", "work")  # setup first: its clone runs before the agent


def _ordered_ids(setting_ids: Mapping[str, Sequence[str]] | None) -> list[str]:
    """Every phase's ids, setup first, each once; ids listed in more phases first (stable)."""
    stored = setting_ids or {}
    seen: list[str] = []
    for phase in _PHASES:
        for setting_id in stored.get(phase) or ():
            if setting_id and setting_id not in seen:
                seen.append(setting_id)
    phases_of = {sid: sum(sid in (stored.get(p) or ()) for p in _PHASES) for sid in seen}
    return sorted(seen, key=lambda sid: -phases_of[sid])


def _read(ids: Sequence[str], user_id: str) -> tuple[dict[str, Settings], User | None]:
    """The rows of `ids` and the session's user (with snapshot), in one session.

    Nothing is read for no ids, and the user is not loaded when no row is found.
    """
    if not ids:
        return {}, None
    with get_session() as db:
        rows = {str(row.id): row for row in db.exec(select(Settings).where(Settings.id.in_(list(ids)))).all()}
        user = load_user_by_id(db, user_id).user if rows else None
        return rows, user


def check_session_prefixes(user_id: str, project: str | None, setting_ids: Mapping[str, Sequence[str]] | None) -> None:
    """Raise the 422 of ``prefix_conflict_error`` when two of the session's usable settings (any phase) share a gateway
    address. Blocking (one session).

    A missing, foreign or unusable setting, or one the gateway never serves, is skipped and logged by id: it has no
    address, as authz would refuse it anyway.
    """
    ids = _ordered_ids(setting_ids)
    rows, user = _read(ids, user_id)
    principal = Principal(user_id, project)
    resolver = IntegrationResolver()
    usable: list[ResolvedIntegration] = []
    for setting_id in ids:
        resolved = resolver.resolve(setting_id, rows, principal, user)
        refusal = resolved if isinstance(resolved, Refusal) else gateway_refusal(resolved.api)
        if refusal is None:
            usable.append(resolved)
        else:
            logger.info(f"CodeMinion git host skipped, {refusal.reason}: setting={setting_id}")
    check_resolved_prefixes(usable, {sid: rows[sid].alias or sid for sid in ids if sid in rows})
