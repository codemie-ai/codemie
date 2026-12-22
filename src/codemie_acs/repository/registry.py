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

from collections.abc import Sequence
from typing import Any, NamedTuple, Protocol

from sqlalchemy import Table, delete, func, insert, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.sql.schema import ColumnCollectionConstraint

from codemie_acs.models import (
    acs_operation,
    acs_operation_key,
    acs_permission,
    acs_registry_revision,
    acs_role,
    acs_role_permission,
    acs_system_authority,
    acs_type_rule,
)
from codemie_acs.vocabulary import ObjectType, OperationVerb, PermissionClass, RolePermissionSource, Verb


class PermissionRecord(Protocol):
    @property
    def code(self) -> str: ...

    @property
    def permission_class(self) -> PermissionClass: ...

    @property
    def parent_code(self) -> str | None: ...

    @property
    def display_name(self) -> str: ...

    @property
    def bypasses_sharing(self) -> bool: ...

    @property
    def type(self) -> ObjectType | None: ...

    @property
    def verb(self) -> Verb | None: ...

    @property
    def member_part(self) -> bool: ...


class TypeRuleRecord(Protocol):
    @property
    def type(self) -> ObjectType: ...

    @property
    def use_implies_view(self) -> bool: ...


class OperationRecord(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def type(self) -> ObjectType | None: ...

    @property
    def permission_code(self) -> str: ...

    @property
    def verb(self) -> OperationVerb | None: ...

    @property
    def any_permission_code(self) -> str | None: ...


class RoleRecord(Protocol):
    @property
    def code(self) -> str: ...

    @property
    def display_name(self) -> str: ...

    @property
    def assign_permission_code(self) -> str | None: ...

    @property
    def confined(self) -> bool: ...


class RolePermissionRecord(Protocol):
    @property
    def role_code(self) -> str: ...

    @property
    def permission_code(self) -> str: ...


class SystemAuthorityRow(NamedTuple):
    label: str
    operation_id: str


def read_revision(connection: Connection) -> int | None:
    return connection.execute(select(acs_registry_revision.c.revision)).scalar_one_or_none()


def _upsert(
    connection: Connection,
    table: Table,
    rows: list[dict[str, Any]],
    conflict: ColumnCollectionConstraint | None = None,
) -> None:
    if not rows:
        return
    statement = pg_insert(table).values(rows)
    keys = (table.primary_key if conflict is None else conflict).columns.keys()
    updated = [name for name in rows[0] if name not in keys]
    current = tuple_(*(table.c[name] for name in updated))
    incoming = tuple_(*(statement.excluded[name] for name in updated))
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=keys if conflict is None else None,
            constraint=conflict,
            set_={name: statement.excluded[name] for name in updated},
            where=current.is_distinct_from(incoming),
        )
    )


def upsert_permissions(connection: Connection, entries: Sequence[PermissionRecord]) -> None:
    rows = [
        {
            "code": entry.code,
            "class": entry.permission_class,
            "parent_code": entry.parent_code,
            "display_name": entry.display_name,
            "bypasses_sharing": entry.bypasses_sharing,
            "type": entry.type,
            "verb": entry.verb,
            "member_part": entry.member_part,
        }
        for entry in entries
    ]
    _upsert(connection, acs_permission, rows)


def upsert_type_rules(connection: Connection, entries: Sequence[TypeRuleRecord]) -> None:
    rows = [{"type": entry.type, "use_implies_view": entry.use_implies_view} for entry in entries]
    _upsert(connection, acs_type_rule, rows)


def upsert_operations(connection: Connection, entries: Sequence[OperationRecord]) -> None:
    rows = [
        {
            "name": entry.name,
            "type": entry.type,
            "permission_code": entry.permission_code,
            "verb": entry.verb,
            "any_permission_code": entry.any_permission_code,
        }
        for entry in entries
    ]
    _upsert(connection, acs_operation, rows, conflict=acs_operation_key)


def read_operation_ids(connection: Connection, names: Sequence[str]) -> dict[tuple[str, ObjectType | None], str]:
    rows = connection.execute(
        select(acs_operation.c.name, acs_operation.c.type, acs_operation.c.id).where(acs_operation.c.name.in_(names))
    )
    return {(name, type_): operation_id for name, type_, operation_id in rows}


def upsert_system_authorities(connection: Connection, rows: Sequence[SystemAuthorityRow]) -> None:
    if not rows:
        return
    values = [row._asdict() for row in rows]
    connection.execute(pg_insert(acs_system_authority).values(values).on_conflict_do_nothing())


def delete_stale_system_authorities(connection: Connection, rows: Sequence[SystemAuthorityRow]) -> None:
    connection.execute(
        delete(acs_system_authority).where(
            tuple_(acs_system_authority.c.label, acs_system_authority.c.operation_id).not_in(
                [tuple(row) for row in rows]
            )
        )
    )


def upsert_roles(connection: Connection, entries: Sequence[RoleRecord]) -> None:
    rows = [
        {
            "code": entry.code,
            "display_name": entry.display_name,
            "assign_permission_code": entry.assign_permission_code,
            "confined": entry.confined,
        }
        for entry in entries
    ]
    _upsert(connection, acs_role, rows)


def insert_registry_role_permissions(connection: Connection, entries: Sequence[RolePermissionRecord]) -> None:
    if not entries:
        return
    rows = [
        {
            "role_code": entry.role_code,
            "permission_code": entry.permission_code,
            "source": RolePermissionSource.REGISTRY,
        }
        for entry in entries
    ]
    connection.execute(pg_insert(acs_role_permission).values(rows).on_conflict_do_nothing())


def delete_stale_registry_role_permissions(
    connection: Connection, role_codes: Sequence[str], kept: Sequence[RolePermissionRecord]
) -> None:
    if not role_codes:
        return
    connection.execute(
        delete(acs_role_permission).where(
            acs_role_permission.c.source == RolePermissionSource.REGISTRY,
            acs_role_permission.c.role_code.in_(role_codes),
            tuple_(acs_role_permission.c.role_code, acs_role_permission.c.permission_code).not_in(
                [(entry.role_code, entry.permission_code) for entry in kept]
            ),
        )
    )


def insert_revision(connection: Connection, revision: int) -> None:
    connection.execute(insert(acs_registry_revision).values(revision=revision, synced_at=func.now()))


def update_revision(connection: Connection, revision: int) -> None:
    connection.execute(update(acs_registry_revision).values(revision=revision, synced_at=func.now()))
