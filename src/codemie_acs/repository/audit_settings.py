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

from contextlib import suppress
from dataclasses import asdict, dataclass

from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from codemie_acs.repository.mode import ModeRow

REASON_SETTING = "acs.reason"
ORIGIN_SETTING = "acs.origin"

_ABORT_TRANSACTION_STATEMENT = text("SELECT 1/0")


class AuditSettingConflictError(Exception):
    """A transaction was given a second, different value of a setting that holds one value per transaction."""


@dataclass(frozen=True)
class AuditIdentity:
    actor_id: str
    subject_id: str
    correlation_id: str
    channel: str


_SET_ALL = text(
    "SELECT set_config('acs.actor_id', :actor_id, true), "
    "set_config('acs.subject_id', :subject_id, true), "
    "set_config('acs.correlation_id', :correlation_id, true), "
    "set_config('acs.channel', :channel, true), "
    "set_config('acs.epoch', :epoch, true)"
)
_SET_ALL_FROM_MODE = text(
    "SELECT set_config('acs.actor_id', :actor_id, true), "
    "set_config('acs.subject_id', :subject_id, true), "
    "set_config('acs.correlation_id', :correlation_id, true), "
    "set_config('acs.channel', :channel, true), "
    "set_config('acs.epoch', COALESCE(CAST(m.epoch AS text), ''), true), "
    "m.mode, m.epoch, m.first_activating_epoch, m.sync_started_at "
    "FROM (SELECT 1) AS one LEFT JOIN acs_mode AS m ON true"
)


def set_audit_settings(connection: Connection, identity: AuditIdentity, epoch: int | None) -> None:
    connection.execute(_SET_ALL, {**asdict(identity), "epoch": "" if epoch is None else str(epoch)})


def set_audit_settings_from_mode(connection: Connection, identity: AuditIdentity) -> ModeRow | None:
    row = connection.execute(_SET_ALL_FROM_MODE, asdict(identity)).one()
    if row.mode is None:
        return None
    return ModeRow(row.mode, row.epoch, row.first_activating_epoch, row.sync_started_at)


def _operation_setting_statement(name: str):
    return text(
        "WITH held AS (SELECT NULLIF(current_setting('" + name + "', true), '') AS value) "
        "SELECT held.value IS NOT NULL AND held.value <> CAST(:value AS text) AS conflict, "
        "set_config('" + name + "', COALESCE(held.value, CAST(:value AS text)), true) "
        "FROM held"
    )


_OPERATION_SETTING_STATEMENTS = {name: _operation_setting_statement(name) for name in (REASON_SETTING, ORIGIN_SETTING)}


def set_audit_operation(session: Session, *, reason: str | None = None, origin: str | None = None) -> None:
    """Record the reason and origin of an operation; a second different value aborts the transaction or savepoint."""
    values = [(name, value) for name, value in ((REASON_SETTING, reason), (ORIGIN_SETTING, origin)) if value]
    connection = session.connection()
    for name, value in values:
        conflict = connection.execute(_OPERATION_SETTING_STATEMENTS[name], {"value": value}).scalar_one()
        if conflict:
            with suppress(DBAPIError):
                connection.execute(_ABORT_TRANSACTION_STATEMENT)
            raise AuditSettingConflictError(f"{name} already holds a different value in this transaction")
