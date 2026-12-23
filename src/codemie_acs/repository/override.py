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
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import ColumnElement, FromClause, Row, Select, and_, case, exists, insert, literal, or_, select
from sqlalchemy.engine import Connection

from codemie_acs.models import acs_override, acs_override_reason
from codemie_acs.vocabulary import OverrideEffect, Writer


class OverrideRow(NamedTuple):
    subject_id: str
    permission_code: str
    effect: OverrideEffect
    expires_at: datetime | None
    reason_id: str
    grantor_id: str
    granted_at: datetime


def override_is_active(
    override: FromClause, at: datetime | ColumnElement[datetime]
) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    return override.c.revoked_at.is_(None), or_(override.c.expires_at.is_(None), override.c.expires_at >= at)


def _is_active_deny(override: FromClause, at: datetime) -> ColumnElement[bool]:
    return and_(override.c.effect == OverrideEffect.DENY, *override_is_active(override, at))


def _uncopied_denies(successors: Mapping[str, str], at: datetime) -> Select:
    copy = acs_override.alias()
    copied = exists().where(
        copy.c.subject_id == acs_override.c.subject_id,
        copy.c.permission_code == case(successors, value=acs_override.c.permission_code),
        copy.c.expires_at.is_not_distinct_from(acs_override.c.expires_at),
        _is_active_deny(copy, at),
    )
    return (
        select(
            acs_override.c.subject_id,
            acs_override.c.permission_code,
            acs_override.c.expires_at,
            acs_override.c.reason_id,
        )
        .where(acs_override.c.permission_code.in_(successors), _is_active_deny(acs_override, at), ~copied)
        .order_by(acs_override.c.granted_at, acs_override.c.id)
    )


def read_uncopied_deny_codes(connection: Connection, successors: Mapping[str, str], at: datetime) -> list[str]:
    return [row.permission_code for row in connection.execute(_uncopied_denies(successors, at))]


def read_next_uncopied_deny(connection: Connection, successors: Mapping[str, str], at: datetime) -> Row | None:
    return connection.execute(_uncopied_denies(successors, at).limit(1)).one_or_none()


def copy_reason(connection: Connection, source_reason_id: str, reason_id: str) -> None:
    source = select(literal(reason_id), acs_override_reason.c.reason).where(
        acs_override_reason.c.id == source_reason_id
    )
    connection.execute(insert(acs_override_reason).from_select(["id", "reason"], source))


def insert_override(connection: Connection, row: OverrideRow, writer: Writer) -> None:
    connection.execute(insert(acs_override).values(**row._asdict(), writer=writer))
