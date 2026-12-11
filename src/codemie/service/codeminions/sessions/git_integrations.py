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

"""The session's git integrations for the E4 ``git.rewrites`` (C127 addressing, EPMCDME-17376).

Read the same way the gateway's sandbox caller kind reads them: the session's setting ids of every phase and the
session's user (with snapshot) in one session, each id resolved by ``IntegrationResolver.resolve`` for that user and
project (its access check and its core Api), then the gateway's own exclusion (`gateway_refusal`: a setting the
gateway never serves claims no address and gets no rewrite). Only an Api that serves git at its primary origin gets a
rewrite: one whose ``route(primary, <base path>/<repo>.git/info/refs)`` is ``git`` (GitLab and GitHub; GitHub's API
origins are extras and get none). A missing, foreign or unusable setting is skipped and logged by id, as authz would
refuse it anyway.
The rewrite builder (``egress.git_rewrites``) gives two settings on one host one rewrite, naming the one listed in the
most phases, else the first, so the setup clone and the agent's own git use the same route.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Final

from sqlmodel import select

from codemie.clients.postgres import get_session
from codemie.configs.logger import logger
from codemie.rest_api.models.settings import Settings
from codemie.service.codeminions.assistant_settings import check_resolved_prefixes
from codemie.service.codeminions.gateway_served import gateway_refusal
from codemie.service.codeminions.sessions.egress import GitIntegration
from codemie.service.integration_credentials.resolver import IntegrationResolver, ResolvedIntegration
from codemie.service.integration_gateway.callers import Principal
from codemie.service.integration_gateway.candidates import host_of
from codemie.service.user.user_by_id_loader import load_user_by_id
from codemie_integrations.api import IntegrationApi
from codemie_integrations.values import Refusal

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

__all__ = ["PHASES", "session_git_integrations"]
PHASES = ("setup", "work")  # setup first: its clone runs before the agent
_GIT_PROBE: Final = "/codemie-probe/repository.git/info/refs"  # a smart-HTTP ref advertisement under the base path


def _ordered_ids(setting_ids: Mapping[str, Sequence[str]] | None) -> list[str]:
    """Every phase's ids, setup first, each once; ids listed in more phases first (stable)."""
    stored = setting_ids or {}
    seen: list[str] = []
    for phase in PHASES:
        for setting_id in stored.get(phase) or ():
            if setting_id and setting_id not in seen:
                seen.append(setting_id)
    phases_of = {sid: sum(sid in (stored.get(p) or ()) for p in PHASES) for sid in seen}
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


def _git_integration(setting_id: str, api: IntegrationApi) -> GitIntegration | None:
    """The rewrite target when the Api serves git at its primary origin, else None."""
    upstream = api.upstream()
    if api.route(upstream.primary, f"{upstream.base_path}{_GIT_PROBE}") != "git":
        return None
    origin = upstream.primary
    return GitIntegration(setting_id, origin.scheme, host_of(origin), origin.effective_port)


def session_git_integrations(
    user_id: str, project: str | None, setting_ids: Mapping[str, Sequence[str]] | None
) -> list[GitIntegration]:
    """The git integrations to rewrite for a session of this user and project. Blocking (one session).

    Raises the 422 of ``prefix_conflict_error`` when two of the session's usable settings (any phase) share a gateway
    address, or one lies under a catalogue ``allow`` row's host.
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
            logger.info(f"CodeMinions git rewrite skipped, {refusal.reason}: setting={setting_id}")
    check_resolved_prefixes(usable, {sid: rows[sid].alias or sid for sid in ids if sid in rows})
    return [git for resolved in usable if (git := _git_integration(resolved.setting_id, resolved.api)) is not None]
