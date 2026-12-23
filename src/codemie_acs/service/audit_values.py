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

import re
from functools import lru_cache

from sqlalchemy import Connection
from sqlalchemy.exc import DBAPIError

from codemie.configs.logger import logger
from codemie_acs.repository.audit_settings import (
    AuditIdentity,
    set_audit_settings,
    set_audit_settings_from_mode,
)
from codemie_acs.repository.mode import ModeRow
from codemie_acs.repository.sqlstate import sqlstate_of
from codemie_acs.service.context import AcsContext, AcsTime, get_request_context
from codemie_acs.service.mode import AcsMode

__all__ = [
    "UnknownModeError",
    "changes_nothing",
    "forget_audit_settings",
    "install_audit_settings",
    "install_before_a_write",
    "record_time",
    "recorded_time",
    "time_from_row",
]

RECORD_KEY = "acs_audit_time"
INSTALLED_KEY = "acs_audit_installed"

_COMMENTS = r"(?:\s|\(|/\*(?>.*?\*/)|--[^\n]*\n)*+"
_READ_START = re.compile(
    _COMMENTS + r"(?:SELECT|WITH|SHOW|SET|SAVEPOINT|RELEASE|ROLLBACK)\b", re.IGNORECASE | re.DOTALL
)
_CHANGE = re.compile(r"\b(?:INSERT\s+INTO|DELETE\s+FROM|MERGE\s+INTO|(?<!FOR )(?<!NO KEY )UPDATE)\b", re.IGNORECASE)
_ROLLBACK = re.compile(r"\s*ROLLBACK\b", re.IGNORECASE)


@lru_cache(maxsize=1024)
def _holds_a_change(statement: str) -> bool:
    return _CHANGE.search(statement) is not None


def changes_nothing(statement: str) -> bool:
    return _READ_START.match(statement) is not None and not _holds_a_change(statement)


class UnknownModeError(ValueError):
    pass


def time_from_row(row: ModeRow) -> AcsTime:
    try:
        mode = AcsMode(row.mode)
    except ValueError as exc:
        raise UnknownModeError(f"unknown mode {row.mode!r}") from exc
    return AcsTime(mode, row.epoch, row.first_activating_epoch, row.sync_started_at)


def recorded_time(connection: Connection) -> AcsTime | None:
    return connection.info.get(RECORD_KEY)


def record_time(connection: Connection, now: AcsTime) -> None:
    connection.info[RECORD_KEY] = now


def _log_read_failed(cause: str, context: AcsContext) -> None:
    logger.error(f"acs_mode_read_failed: cause={cause}, correlation_id={context.correlation_id or ''}, domain=acs")


def _set_and_read_mode(connection: Connection, context: AcsContext, identity: AuditIdentity) -> ModeRow | None:
    try:
        return set_audit_settings_from_mode(connection, identity)
    except DBAPIError as exc:
        _log_read_failed(f"{type(exc).__name__}, sqlstate={sqlstate_of(exc)}", context)
        raise


def _time_of(context: AcsContext, row: ModeRow | None) -> AcsTime | None:
    if row is None:
        _log_read_failed("no row", context)
        return None
    try:
        now = time_from_row(row)
    except UnknownModeError:
        _log_read_failed("unknown mode", context)
        return None
    return now if context.time is None else context.time.get_or_fill(lambda: now)


def _identity_of(context: AcsContext) -> AuditIdentity:
    return AuditIdentity(
        actor_id=context.caller.id,
        subject_id=context.effective_subject.id,
        correlation_id=context.correlation_id or "",
        channel="" if context.channel is None else str(context.channel),
    )


def forget_audit_settings(connection: Connection) -> None:
    connection.info.pop(RECORD_KEY, None)
    connection.info.pop(INSTALLED_KEY, None)


def install_before_a_write(connection: Connection, _cursor: object, statement: str, *_: object) -> None:
    if _ROLLBACK.match(statement):
        connection.info.pop(INSTALLED_KEY, None)
    elif INSTALLED_KEY not in connection.info and get_request_context() is not None and not changes_nothing(statement):
        install_audit_settings(connection)


def install_audit_settings(connection: Connection) -> None:
    context = get_request_context()
    if context is None:
        return
    identity = _identity_of(context)
    now = recorded_time(connection) if context.time is None else context.time.value or recorded_time(connection)
    installed_epoch = None
    if now is None:
        row = _set_and_read_mode(connection, context, identity)
        installed_epoch = None if row is None else row.epoch
        now = _time_of(context, row)
    epoch = None if now is None else now.epoch
    if epoch != installed_epoch:
        set_audit_settings(connection, identity, epoch)
    if now is not None:
        record_time(connection, now)
    connection.info[INSTALLED_KEY] = True
