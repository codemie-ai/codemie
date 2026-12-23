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

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.engine import Connection, RootTransaction
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from sqlmodel import Session as SqlModelSession

from codemie.clients.postgres import get_session, transactional_session
from codemie_acs.repository.audit_settings import set_audit_operation
from codemie_acs.repository.locks import AcsLockKey, xact_lock_shared
from codemie_acs.repository.mode import read_mode_row
from codemie_acs.repository.relation import PROJECT_NAME_PARAM, TIME_PARAM, permission_provenance, subject_binds
from codemie_acs.service.audit_values import UnknownModeError, install_audit_settings, recorded_time, time_from_row
from codemie_acs.service.codes import (
    MODE_CHANGED_HELP,
    MODE_CHANGED_MESSAGE,
    READ_ONLY_MODE_HELP,
    READ_ONLY_MODE_MESSAGE,
    AcsCode,
    raise_acs_code,
)
from codemie_acs.service.context import AcsTime
from codemie_acs.service.errors import raise_check_failed
from codemie_acs.service.mode import ACTIVATED_MODES
from codemie_acs.vocabulary import SubjectType, Writer

__all__ = [
    "ProvenanceDifference",
    "ProvenanceRow",
    "WriteScope",
    "preview_native_write",
    "run_native_write",
]

FRESH_READ_SITE = "write_service.fresh_mode_read"
BLOCK_SITE = "write_service.block"
PROBE = text("SELECT 1")


@dataclass(frozen=True)
class WriteScope:
    session: Session
    writer: Writer


@dataclass(frozen=True)
class ProvenanceRow:
    subject_id: str
    subject_type: SubjectType
    values: tuple[tuple[str, object], ...]


@dataclass(frozen=True)
class ProvenanceDifference:
    added: tuple[ProvenanceRow, ...]
    removed: tuple[ProvenanceRow, ...]


def run_native_write[T](block: Callable[[WriteScope], T], *, reason_id: str | None = None) -> T:
    with _write_transaction(reason_id) as session:
        return _run_block(block, session)


def preview_native_write(
    block: Callable[[WriteScope], object],
    *,
    subjects: Sequence[tuple[str, SubjectType]],
    project_name: str | None,
    reason_id: str | None = None,
) -> ProvenanceDifference:
    with _write_transaction(reason_id) as session:
        now = datetime.now(UTC)
        before = _provenance(session, subjects, project_name, now)
        _run_block(block, session)
        session.flush()
        after = _provenance(session, subjects, project_name, now)
        session.rollback()
    return ProvenanceDifference(added=tuple((after - before).elements()), removed=tuple((before - after).elements()))


@contextmanager
def _write_transaction(reason_id: str | None) -> Iterator[Session]:
    _refuse_outer_transaction()
    with transactional_session() as session:
        time = _transaction_time(session)
        _refuse_read_only_mode(time)
        connection = session.connection()
        _wait_for_fence(connection)
        _refuse_mode_change(connection, time, FRESH_READ_SITE)
        _enter_operation(session, reason_id)
        yield session


def _refuse_outer_transaction() -> None:
    with get_session() as session:
        if not isinstance(session, SqlModelSession):
            raise_check_failed("write_service.outer_transaction", "ambient transaction open")


def _transaction_time(session: Session) -> AcsTime:
    try:
        connection = session.connection()
        install_audit_settings(connection)
        time = recorded_time(connection)
    except DBAPIError as exc:
        raise_check_failed("write_service.transaction_time", "mode read failed", exc)
    if time is None:
        raise_check_failed("write_service.transaction_time", "no recorded time")
    return time


def _refuse_read_only_mode(time: AcsTime) -> None:
    if time.mode not in ACTIVATED_MODES:
        raise_acs_code(AcsCode.READ_ONLY_MODE, READ_ONLY_MODE_MESSAGE, READ_ONLY_MODE_HELP)


def _wait_for_fence(connection: Connection) -> None:
    xact_lock_shared(connection, AcsLockKey.FENCE)


def _refuse_mode_change(connection: Connection, begin_time: AcsTime, site: str) -> None:
    try:
        row = read_mode_row(connection)
    except Exception as exc:
        raise_check_failed(site, "mode read failed", exc)
    if row is None:
        raise_check_failed(site, "no row")
    try:
        fresh = time_from_row(row)
    except UnknownModeError as exc:
        raise_check_failed(site, "unknown mode", exc)
    if fresh.epoch != begin_time.epoch and (begin_time.mode in ACTIVATED_MODES) != (fresh.mode in ACTIVATED_MODES):
        raise_acs_code(AcsCode.MODE_CHANGED, MODE_CHANGED_MESSAGE, MODE_CHANGED_HELP)


def _enter_operation(session: Session, reason_id: str | None) -> None:
    set_audit_operation(session, reason=reason_id)


def _run_block[T](block: Callable[[WriteScope], T], session: Session) -> T:
    connection = session.connection()
    transaction = connection.get_transaction()
    with get_session() as joined:
        result = block(WriteScope(joined, Writer.WRITE_SERVICE))
    _refuse_lost_transaction(connection, transaction)
    return result


def _refuse_lost_transaction(connection: Connection, transaction: RootTransaction | None) -> None:
    if connection.get_transaction() is not transaction:
        raise_check_failed(BLOCK_SITE, "the block ended the transaction")
    try:
        connection.execute(PROBE)
    except Exception as exc:
        raise_check_failed(BLOCK_SITE, "the block left a failed transaction", exc)


def _provenance(
    session: Session, subjects: Sequence[tuple[str, SubjectType]], project_name: str | None, now: datetime
) -> Counter[ProvenanceRow]:
    rows: Counter[ProvenanceRow] = Counter()
    for subject_id, subject_type in subjects:
        binds = {**subject_binds(subject_id, subject_type), TIME_PARAM: now, PROJECT_NAME_PARAM: project_name}
        for row in session.execute(permission_provenance(), binds).mappings():
            rows[ProvenanceRow(subject_id, subject_type, tuple(row.items()))] += 1
    return rows
