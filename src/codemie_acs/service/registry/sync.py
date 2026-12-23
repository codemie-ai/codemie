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
from datetime import UTC, datetime

from sqlalchemy.engine import Connection

from codemie.clients.postgres import PostgresClient
from codemie.configs.logger import logger
from codemie_acs.repository.locks import AcsLockKey, xact_lock
from codemie_acs.repository.mode import read_mode_row
from codemie_acs.repository.override import read_uncopied_deny_codes
from codemie_acs.repository.registry import (
    delete_stale_role_permissions,
    delete_stale_system_authorities,
    insert_new_permissions,
    insert_new_role_permissions,
    insert_new_system_authorities,
    insert_revision,
    read_operation_ids,
    read_retired_flags,
    read_revision,
    retire_permissions,
    update_revision,
    upsert_operations,
    upsert_permissions,
    upsert_roles,
    upsert_type_rules,
)
from codemie_acs.service.errors import RegistryInvalidError, raise_check_failed
from codemie_acs.service.mode import ACTIVATED_MODES, AcsMode
from codemie_acs.service.registry.deny_copy import copy_denies
from codemie_acs.service.registry.entries import Registry
from codemie_acs.service.registry.rows import (
    Row,
    operation_rows,
    permission_rows,
    role_permission_rows,
    role_rows,
    type_rule_rows,
)
from codemie_acs.service.system_context import system_context
from codemie_acs.vocabulary import Writer


def _system_authority_rows(connection: Connection, registry: Registry) -> list[Row]:
    names = sorted({key.name for entry in registry.system_authorities for key in entry.operations})
    if not names:
        return []
    operation_ids = read_operation_ids(connection, names)
    return [
        {"label": entry.label, "operation_id": operation_ids[key]}
        for entry in registry.system_authorities
        for key in entry.operations
    ]


def _checked_retired_flags(connection: Connection, registry: Registry) -> dict[str, bool]:
    flags = read_retired_flags(connection)
    listed = {entry.code for entry in registry.permissions}
    retiring = {entry.code for entry in registry.retirements}
    problems = []
    for code, retired in sorted(flags.items()):
        if retired and code in listed:
            problems.append(f"it lists the permission {code!r}, which is retired in the database")
        elif not retired and code not in listed and code not in retiring:
            problems.append(f"it neither lists nor retires the permission {code!r}, which is active in the database")
    if problems:
        raise RegistryInvalidError(problems)
    return flags


def _write(connection: Connection, registry: Registry, successors: Mapping[str, str]) -> None:
    upsert_permissions(connection, permission_rows(registry), Writer.REGISTRY_SYNC)
    upsert_type_rules(connection, type_rule_rows(registry), Writer.REGISTRY_SYNC)
    upsert_operations(connection, operation_rows(registry), Writer.REGISTRY_SYNC)
    system_authorities = _system_authority_rows(connection, registry)
    insert_new_system_authorities(connection, system_authorities, Writer.REGISTRY_SYNC)
    delete_stale_system_authorities(connection, system_authorities)
    upsert_roles(connection, role_rows(registry), Writer.REGISTRY_SYNC)
    role_permissions = role_permission_rows(registry)
    insert_new_role_permissions(connection, role_permissions, Writer.REGISTRY_SYNC)
    retire_permissions(connection, successors, Writer.REGISTRY_SYNC)
    delete_stale_role_permissions(connection, [entry.code for entry in registry.roles], role_permissions)


def _revision_label(revision: int | None) -> str:
    return "none" if revision is None else str(revision)


def sync(registry: Registry) -> None:
    with system_context("registry-sync"):
        _sync(registry)


def _is_older(database_revision: int | None, revision: int) -> bool:
    return database_revision is None or database_revision < revision


def _locked_revision(connection: Connection, registry: Registry) -> int | None:
    revision = read_revision(connection)
    if not _is_older(revision, registry.revision):
        return revision
    if registry.retirements:
        xact_lock(connection, AcsLockKey.FENCE)
    xact_lock(connection, AcsLockKey.REGISTRY)
    return read_revision(connection)


def _pending_successors(connection: Connection, registry: Registry) -> dict[str, str]:
    flags = _checked_retired_flags(connection, registry)
    return {entry.code: entry.successor_code for entry in registry.retirements if flags.get(entry.code) is False}


def _must_copy_denies(connection: Connection, successors: Mapping[str, str]) -> bool:
    if not successors:
        return False
    row = read_mode_row(connection)
    if row is None:
        raise_check_failed("registry_sync.mode", "no row")
    codes = read_uncopied_deny_codes(connection, successors, datetime.now(UTC))
    if codes and AcsMode(row.mode) not in ACTIVATED_MODES:
        logger.warning(
            f"acs_registry_denies_dropped: mode={row.mode}, codes={','.join(sorted(set(codes)))}, "
            f"count={len(codes)}, domain=acs"
        )
        return False
    return bool(codes)


def _write_revision(connection: Connection, revision: int, database_revision: int | None) -> None:
    if database_revision is None:
        insert_revision(connection, revision)
    else:
        update_revision(connection, revision)


def _write_unless_denies_need_copies(registry: Registry) -> dict[str, str]:
    revision = registry.revision
    with PostgresClient.get_engine().begin() as connection:
        database_revision = _locked_revision(connection, registry)
        written = _is_older(database_revision, revision)
        if written:
            successors = _pending_successors(connection, registry)
            if _must_copy_denies(connection, successors):
                insert_new_permissions(connection, permission_rows(registry), Writer.REGISTRY_SYNC)
                return successors
            _write(connection, registry, successors)
            _write_revision(connection, revision, database_revision)
    logger.info(
        f"acs_registry_sync: revision={revision}, database_revision={_revision_label(database_revision)}, "
        f"written={str(written).lower()}, domain=acs"
    )
    return {}


def _sync(registry: Registry) -> None:
    while successors := _write_unless_denies_need_copies(registry):
        copy_denies(successors, registry.revision)
