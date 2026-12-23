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

from collections.abc import Mapping, Sequence
from typing import Any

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
from codemie_acs.vocabulary import ObjectType, RolePermissionSource, Writer

type Rows = Sequence[Mapping[str, Any]]


def read_revision(connection: Connection) -> int | None:
    return connection.execute(select(acs_registry_revision.c.revision)).scalar_one_or_none()


def read_retired_flags(connection: Connection) -> dict[str, bool]:
    rows = connection.execute(select(acs_permission.c.code, acs_permission.c.retired_at.is_not(None)))
    return dict(rows.tuples().all())


def _upsert(
    connection: Connection,
    table: Table,
    rows: Rows,
    writer: Writer,
    conflict: ColumnCollectionConstraint | None = None,
) -> None:
    if not rows:
        return
    statement = pg_insert(table).values([{**row, "writer": writer} for row in rows])
    keys = (table.primary_key if conflict is None else conflict).columns.keys()
    updated = [name for name in rows[0] if name not in keys]
    current = tuple_(*(table.c[name] for name in updated))
    incoming = tuple_(*(statement.excluded[name] for name in updated))
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=keys if conflict is None else None,
            constraint=conflict,
            set_={name: statement.excluded[name] for name in [*updated, "writer"]},
            where=current.is_distinct_from(incoming),
        )
    )


def _insert_new(connection: Connection, table: Table, rows: Rows, **shared: Any) -> None:
    if rows:
        connection.execute(pg_insert(table).values([{**row, **shared} for row in rows]).on_conflict_do_nothing())


def upsert_permissions(connection: Connection, rows: Rows, writer: Writer) -> None:
    _upsert(connection, acs_permission, rows, writer)


def insert_new_permissions(connection: Connection, rows: Rows, writer: Writer) -> None:
    _insert_new(connection, acs_permission, rows, writer=writer)


def retire_permissions(connection: Connection, successors: Mapping[str, str], writer: Writer) -> None:
    for code, successor_code in successors.items():
        connection.execute(
            update(acs_permission)
            .where(acs_permission.c.code == code)
            .values(retired_at=func.now(), successor_code=successor_code, writer=writer)
        )


def upsert_type_rules(connection: Connection, rows: Rows, writer: Writer) -> None:
    _upsert(connection, acs_type_rule, rows, writer)


def upsert_operations(connection: Connection, rows: Rows, writer: Writer) -> None:
    _upsert(connection, acs_operation, rows, writer, conflict=acs_operation_key)


def read_operation_ids(connection: Connection, names: Sequence[str]) -> dict[tuple[str, ObjectType | None], str]:
    rows = connection.execute(
        select(acs_operation.c.name, acs_operation.c.type, acs_operation.c.id).where(acs_operation.c.name.in_(names))
    )
    return {(name, type_): operation_id for name, type_, operation_id in rows}


def insert_new_system_authorities(connection: Connection, rows: Rows, writer: Writer) -> None:
    _insert_new(connection, acs_system_authority, rows, writer=writer)


def delete_stale_system_authorities(connection: Connection, kept: Rows) -> None:
    connection.execute(
        delete(acs_system_authority).where(
            tuple_(acs_system_authority.c.label, acs_system_authority.c.operation_id).not_in(
                [(row["label"], row["operation_id"]) for row in kept]
            )
        )
    )


def upsert_roles(connection: Connection, rows: Rows, writer: Writer) -> None:
    _upsert(connection, acs_role, rows, writer)


def insert_new_role_permissions(connection: Connection, rows: Rows, writer: Writer) -> None:
    _insert_new(connection, acs_role_permission, rows, source=RolePermissionSource.REGISTRY, writer=writer)


def delete_stale_role_permissions(connection: Connection, role_codes: Sequence[str], kept: Rows) -> None:
    if not role_codes:
        return
    retired = select(acs_permission.c.code).where(acs_permission.c.retired_at.is_not(None))
    connection.execute(
        delete(acs_role_permission).where(
            acs_role_permission.c.source == RolePermissionSource.REGISTRY,
            acs_role_permission.c.role_code.in_(role_codes),
            acs_role_permission.c.permission_code.not_in(retired),
            tuple_(acs_role_permission.c.role_code, acs_role_permission.c.permission_code).not_in(
                [(row["role_code"], row["permission_code"]) for row in kept]
            ),
        )
    )


def insert_revision(connection: Connection, revision: int) -> None:
    connection.execute(insert(acs_registry_revision).values(revision=revision, synced_at=func.now()))


def update_revision(connection: Connection, revision: int) -> None:
    connection.execute(update(acs_registry_revision).values(revision=revision, synced_at=func.now()))
