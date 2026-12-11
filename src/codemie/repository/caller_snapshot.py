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

"""The gateway caller snapshot: the one SELECT ``CodeMinionsSessionRepository.current_caller_snapshot`` runs, and
the ``CallerRows`` it builds from that statement's rows.

The statement joins the actor's current binding and session to the owner's users row, IDP snapshot, project
memberships and the session's phase settings. PostgreSQL only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import Select, Text, cast, func, true
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.sql.selectable import ScalarSelect
from sqlmodel import select

from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsSession
from codemie.rest_api.models.settings import Settings
from codemie.rest_api.models.user_management import UserDB, UserProject

_S = CodeMinionsSession
_B = CodeMinionsBinding


@dataclass(frozen=True)
class ProjectMembership:
    """One ``user_projects`` row of the owner, as ``user_from_rows`` and ``resolve_membership_default`` read it."""

    project_name: str
    is_project_admin: bool
    is_default: bool


@dataclass(frozen=True)
class CallerRows:
    """What ``current_caller_snapshot`` read in its one statement. Every model is detached and fully loaded.

    ``user`` is the owner's users row only when it is active (``is_active`` and not deleted); ``has_user_row`` says a
    row exists, active or not. ``settings`` are the rows of the session's phase setting ids, in stored order, with
    their (encrypted) credential values; an id with no row is left out. Knowledge bases are not read: ``Ability`` READ
    on a setting never uses them. The repr names setting ids only.
    """

    binding: CodeMinionsBinding
    session: CodeMinionsSession
    user: UserDB | None
    has_user_row: bool
    memberships: tuple[ProjectMembership, ...]
    settings: tuple[Settings, ...]

    @property
    def setting_ids(self) -> tuple[str, ...]:
        return tuple(setting.id for setting in self.settings)

    def __repr__(self) -> str:
        return (
            f"CallerRows(binding_id={self.binding.id!r}, session_id={self.session.id!r}, "
            f"has_user={self.user is not None}, has_user_row={self.has_user_row}, "
            f"memberships={len(self.memberships)}, setting_ids={self.setting_ids!r})"
        )


def _aggregated(expression: Any, user_id: Any, table_model: Any, order_by: Any) -> ScalarSelect:
    """One JSON array of ``expression`` over the owner's ``table_model`` rows, ordered by ``order_by``; NULL when the
    owner has none. Correlates to the enclosing session row through ``user_id``."""
    return (
        select(func.json_agg(aggregate_order_by(expression, order_by)))
        .where(table_model.user_id == user_id)
        .scalar_subquery()
    )


def caller_snapshot_statement(actor_name: str, actor_uid: str) -> Select:
    """The one SELECT behind ``current_caller_snapshot``: the actor's current binding (``current_binding_id``) with its
    session, the owner's users row and IDP snapshot (LEFT JOINs on the session's ``user_id``), the owner's project
    memberships as one JSON array (a scalar subquery, so it multiplies no rows), and a LEFT
    JOIN of the session's phase setting ids (``jsonb_array_elements_text`` in FROM, implicitly lateral) to their
    ``settings`` rows. At most one row per phase setting id, one when there are none. The session row brings its public
    host group ids (``public_hosts``) in the same statement. PostgreSQL only."""
    # The session repository imports this module, so its shared current-binding rule is read at call time.
    from codemie.repository.codeminions_session_repository import current_binding_id

    # A function in FROM may reference earlier FROM items without the LATERAL keyword (PostgreSQL); the column list
    # names the ordinality column so the rows keep the stored order.
    phase_ids = (
        func.jsonb_array_elements_text(_S.setting_ids.op("->")(cast(_S.phase, Text)))
        .table_valued("value", with_ordinality="position")
        .render_derived(name="phase_setting")
    )
    memberships = _aggregated(
        func.json_build_object(
            "project_name",
            UserProject.project_name,
            "is_project_admin",
            UserProject.is_project_admin,
            "is_default",
            UserProject.is_default,
        ),
        _S.user_id,
        UserProject,
        UserProject.project_name,
    )
    return (
        select(_B, _S, UserDB, Settings, memberships)
        .join(_S, _S.id == _B.session_id)
        .outerjoin(UserDB, UserDB.id == _S.user_id)
        .outerjoin(phase_ids, true())
        .outerjoin(Settings, Settings.id == phase_ids.c.value)
        .where(_B.actor_name == actor_name, _B.actor_uid == actor_uid, _B.id == current_binding_id(_B.session_id))
        .order_by(phase_ids.c.position)
    )


def caller_rows(rows: list[Any]) -> CallerRows:
    """``CallerRows`` from the statement's rows (one per phase setting id; every row repeats the other columns)."""
    binding, session, user, _, memberships = rows[0]
    active = user is not None and bool(user.is_active) and user.deleted_at is None
    return CallerRows(
        binding=binding,
        session=session,
        user=user if active else None,
        has_user_row=user is not None,
        memberships=tuple(
            ProjectMembership(m["project_name"], bool(m["is_project_admin"]), bool(m["is_default"]))
            for m in memberships or ()
        ),
        settings=tuple(row[3] for row in rows if row[3] is not None),
    )
