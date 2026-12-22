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

import time

from sqlalchemy.engine import Connection

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie.configs.logger import logger
from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService
from codemie_acs.repository.locks import AcsLockKey, xact_lock
from codemie_acs.repository.registry import (
    SystemAuthorityRow,
    delete_stale_registry_role_permissions,
    delete_stale_system_authorities,
    insert_registry_role_permissions,
    insert_revision,
    read_operation_ids,
    read_revision,
    update_revision,
    upsert_operations,
    upsert_permissions,
    upsert_roles,
    upsert_system_authorities,
    upsert_type_rules,
)
from codemie_acs.service.errors import RegistryWaitTimeoutError
from codemie_acs.service.registry.entries import Registry
from codemie_acs.service.system_context import system_context

ISOLATION_LEVEL = "READ COMMITTED"
POLL_INTERVAL_SECONDS = 2
WAIT_TIMEOUT_METRIC = "acs_registry_wait_timeout"


def _connection() -> Connection:
    return PostgresClient.get_engine().connect().execution_options(isolation_level=ISOLATION_LEVEL)


def _system_authority_rows(connection: Connection, registry: Registry) -> list[SystemAuthorityRow]:
    names = sorted({key.name for entry in registry.system_authorities for key in entry.operations})
    if not names:
        return []
    operation_ids = read_operation_ids(connection, names)
    return [
        SystemAuthorityRow(entry.label, operation_ids[key])
        for entry in registry.system_authorities
        for key in entry.operations
    ]


def _write(connection: Connection, registry: Registry) -> None:
    upsert_permissions(connection, registry.permissions)
    upsert_type_rules(connection, registry.type_rules)
    upsert_operations(connection, registry.operations)
    system_authorities = _system_authority_rows(connection, registry)
    upsert_system_authorities(connection, system_authorities)
    delete_stale_system_authorities(connection, system_authorities)
    upsert_roles(connection, registry.roles)
    insert_registry_role_permissions(connection, registry.role_permissions)
    delete_stale_registry_role_permissions(
        connection, [entry.code for entry in registry.roles], registry.role_permissions
    )


def _revision_label(revision: int | None) -> str:
    return "none" if revision is None else str(revision)


def sync(registry: Registry) -> None:
    with system_context("registry-sync"):
        _sync(registry)


def _sync(registry: Registry) -> None:
    revision = registry.revision
    with _connection() as connection, connection.begin():
        xact_lock(connection, AcsLockKey.REGISTRY)
        database_revision = read_revision(connection)
        written = database_revision is None or database_revision < revision
        if written:
            _write(connection, registry)
            if database_revision is None:
                insert_revision(connection, revision)
            else:
                update_revision(connection, revision)
    logger.info(
        f"acs_registry_sync: revision={revision}, database_revision={_revision_label(database_revision)}, "
        f"written={str(written).lower()}, domain=acs"
    )


def _read_database_revision() -> int | None:
    with _connection() as connection, connection.begin():
        return read_revision(connection)


def wait(revision: int) -> None:
    started = time.monotonic()
    while True:
        database_revision = _read_database_revision()
        if database_revision is not None and database_revision >= revision:
            return
        if time.monotonic() - started > config.ACS_REGISTRY_WAIT_SECONDS:
            logger.error(
                f"acs_registry_wait_timeout: revision={revision}, "
                f"database_revision={_revision_label(database_revision)}, domain=acs"
            )
            BaseMonitoringService.send_count_metric(name=WAIT_TIMEOUT_METRIC)
            raise RegistryWaitTimeoutError(revision, database_revision)
        time.sleep(POLL_INTERVAL_SECONDS)
