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

"""Batched resolution of creator user IDs to display names.

Shared by Budgets (EPMCDME-15628) and Cost Centers (EPMCDME-18912). Ids that cannot be resolved to a
user that is not soft-deleted (unknown or soft-deleted) are left out of the returned map, so callers render
"no name" instead of falling back to the raw id. Deactivated users still resolve.

Two modes, selected with the keyword-only ``exact_ids`` flag:
- ``exact_ids=False`` (default, Budgets): only UUID-shaped ids are looked up; any other value is dropped.
- ``exact_ids=True`` (Cost Centers): every id is matched against ``User.id`` exactly, so local-auth users
  stored with a non-UUID id resolve too. Matching is still on ``User.id`` only: never email, never username,
  and the raw id is never returned as a fallback name.
"""

from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from codemie.clients.postgres import get_async_session
from codemie.configs import logger
from codemie.repository.user_repository import user_repository

SYSTEM_CREATOR_ID = "system"


def creator_ids_to_resolve(creator_ids: Iterable[str | None]) -> set[str]:
    """Distinct creator ids worth a lookup: drops None, empty strings and the system creator."""
    return {creator_id for creator_id in creator_ids if creator_id and creator_id != SYSTEM_CREATOR_ID}


async def resolve_creator_names(
    session: AsyncSession, creator_ids: Iterable[str | None], *, exact_ids: bool = False
) -> dict[str, str]:
    """Map creator ids to display names using one batched lookup on the caller's session.

    ``exact_ids=False`` (Budgets) drops non-UUID ids; ``exact_ids=True`` (Cost Centers) matches every id on
    ``User.id`` exactly. See the module docstring.

    Errors propagate unchanged. The caller owns the session, and a failed statement can leave a PostgreSQL
    transaction unusable, so swallowing the error here would hide that from the caller (Budgets keeps its
    original behaviour this way). Cost Centers degrade in lookup_creator_names instead.
    """
    ids = creator_ids_to_resolve(creator_ids)
    if not ids:
        return {}
    if exact_ids:
        users = await user_repository.aget_users_by_exact_ids(session, ids)
    else:
        users = await user_repository.aget_users_by_ids(session, ids)
    names = {user_id: (user.name or user.username) for user_id, user in users.items()}
    return {user_id: name for user_id, name in names.items() if name}


async def lookup_creator_names(creator_ids: Iterable[str | None], *, exact_ids: bool = False) -> dict[str, str]:
    """Like resolve_creator_names, but opens its own async session and degrades on failure.

    Opens no session when there is nothing to resolve. Any failure, including opening the session, logs a
    warning and returns an empty map, so the caller's read is never affected by the name lookup.
    """
    ids = creator_ids_to_resolve(creator_ids)
    if not ids:
        return {}
    try:
        async with get_async_session() as session:
            return await resolve_creator_names(session, ids, exact_ids=exact_ids)
    except Exception as exc:
        logger.warning(f"creator_names_lookup_failed: id_count={len(ids)}, error_type={type(exc).__name__}")
        return {}
