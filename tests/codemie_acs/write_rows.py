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

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from types import TracebackType

from sqlalchemy import Row, event, insert, text
from sqlalchemy.engine import Connection, Engine, RootTransaction

from codemie.clients.postgres import PostgresClient
from codemie.rest_api.security.user import User
from codemie_acs.models import acs_override, acs_override_reason
from codemie_acs.service.context import AcsContext, make_context, reset_request_context, set_request_context
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.write_service import (
    ProvenanceDifference,
    WriteScope,
    preview_native_write,
    run_native_write,
)
from codemie_acs.vocabulary import OverrideEffect, PermissionClass, SubjectType
from tests.codemie_acs.acs_rows import GRANTED_AT, GRANTOR, add_permission, add_subject
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.history_rows import SCHEMA, events, set_context, start_sync

SUBJECT_ID = "write-subject"
PERMISSION_CODE = "write:test"
CORRELATION_ID = "write-correlation"
WRITER = User(id="write-caller", username="write-caller", name="Write Caller")
LOCK_WAIT_SECONDS = 10
LOCK_POLL_SECONDS = 0.005

REFUSE_EVENT_WRITES = text(
    f"ALTER TABLE {SCHEMA}.acs_history_event ADD CONSTRAINT acs_history_event_refused CHECK (false) NOT VALID"
)
HOLD_EXCLUSIVE_FENCE = text("SELECT pg_advisory_xact_lock(4277075, 2)")
WAITING_SHARED_FENCES = text(
    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 4277075 AND objid = 2 "
    "AND mode = 'ShareLock' AND NOT granted "
    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
)
SWITCH_MODE = text(f"UPDATE {SCHEMA}.acs_mode SET mode = :mode, epoch = epoch + 1")
OVERRIDE_WRITERS = text(f"SELECT id, writer::text AS writer FROM {SCHEMA}.acs_override")
REASON_IDS = text(f"SELECT id FROM {SCHEMA}.acs_override_reason")


class DenyOverrideBlock:
    def __init__(self, override_id: str, reason_id: str, subject_id: str, permission_code: str) -> None:
        self.override_id = override_id
        self.reason_id = reason_id
        self.subject_id = subject_id
        self.permission_code = permission_code
        self.calls = 0

    def __call__(self, scope: WriteScope) -> str:
        self.calls += 1
        scope.session.execute(
            insert(acs_override_reason).values(id=self.reason_id, reason=f"reason of {self.override_id}")
        )
        scope.session.execute(
            insert(acs_override).values(
                id=self.override_id,
                subject_id=self.subject_id,
                permission_code=self.permission_code,
                effect=OverrideEffect.DENY,
                reason_id=self.reason_id,
                grantor_id=GRANTOR,
                granted_at=GRANTED_AT,
                writer=scope.writer,
            )
        )
        return self.override_id


def deny_override(override_id: str = "write-override") -> DenyOverrideBlock:
    return DenyOverrideBlock(override_id, f"{override_id}-reason", SUBJECT_ID, PERMISSION_CODE)


def run_write(block: DenyOverrideBlock) -> str:
    return run_native_write(block, reason_id=block.reason_id)


def run_preview(block: DenyOverrideBlock) -> ProvenanceDifference:
    return preview_native_write(
        block, subjects=[(block.subject_id, SubjectType.USER)], project_name=None, reason_id=block.reason_id
    )


def seed_world(sync_engine: Engine, mode: AcsMode, *, sync: bool = True) -> None:
    add_subject(sync_engine, SUBJECT_ID)
    add_permission(sync_engine, PERMISSION_CODE, PermissionClass.PLATFORM)
    set_mode(sync_engine, mode)
    if sync:
        start_sync(sync_engine)


@contextmanager
def request_context(correlation_id: str = CORRELATION_ID) -> Iterator[AcsContext]:
    context = make_context(WRITER, correlation_id)
    token = set_request_context(context)
    try:
        yield context
    finally:
        reset_request_context(token)


class ModeSwitchHolder:
    def __init__(self, sync_engine: Engine, mode: AcsMode | None = None) -> None:
        self._engine = sync_engine
        self._mode = mode
        self._connection: Connection | None = None
        self._transaction: RootTransaction | None = None

    def __enter__(self) -> ModeSwitchHolder:
        self._connection = self._engine.connect()
        self._transaction = self._connection.begin()
        self._connection.execute(HOLD_EXCLUSIVE_FENCE)
        if self._mode is not None:
            set_context(self._connection)
            self._connection.execute(SWITCH_MODE, {"mode": self._mode})
        return self

    def release(self) -> None:
        if self._transaction is not None and self._transaction.is_active:
            self._transaction.commit()

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if self._transaction is not None and self._transaction.is_active:
            if exc_type is None:
                self._transaction.commit()
            else:
                self._transaction.rollback()
        if self._connection is not None:
            self._connection.close()


def waiting_shared_fences(sync_engine: Engine) -> int:
    with sync_engine.connect() as connection:
        return connection.execute(WAITING_SHARED_FENCES).scalar_one()


def wait_for_shared_fence(sync_engine: Engine) -> int:
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        waiting = waiting_shared_fences(sync_engine)
        if waiting >= 1 or time.monotonic() >= deadline:
            return waiting
        time.sleep(LOCK_POLL_SECONDS)


class WriteInThread:
    def __init__(
        self,
        block: DenyOverrideBlock,
        call: Callable[[DenyOverrideBlock], object] = run_write,
        context: Callable[[], AbstractContextManager[object]] = request_context,
    ) -> None:
        self.block = block
        self._call = call
        self._context = context
        self._results: list[object] = []
        self._errors: list[BaseException] = []
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            with self._context():
                self._results.append(self._call(self.block))
        except BaseException as exc:
            self._errors.append(exc)

    def start(self) -> None:
        self._thread.start()

    def outcome(self) -> object:
        self._thread.join(LOCK_WAIT_SECONDS)
        if self._thread.is_alive():
            raise AssertionError("the write did not finish in time")
        if self._errors:
            raise self._errors[0]
        return self._results[0]

    def __enter__(self) -> WriteInThread:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        if self._thread.ident is not None:
            self._thread.join(LOCK_WAIT_SECONDS)


class BeginCounter:
    def __init__(self) -> None:
        self.count = 0

    def record(self, connection: Connection) -> None:
        self.count += 1


@contextmanager
def counted_begins() -> Iterator[BeginCounter]:
    engine = PostgresClient.get_engine()
    counter = BeginCounter()
    event.listen(engine, "begin", counter.record)
    try:
        yield counter
    finally:
        event.remove(engine, "begin", counter.record)


def override_writers(sync_engine: Engine) -> dict[str, str | None]:
    with sync_engine.connect() as connection:
        return {row.id: row.writer for row in connection.execute(OVERRIDE_WRITERS)}


def reason_ids(sync_engine: Engine) -> set[str]:
    with sync_engine.connect() as connection:
        return set(connection.execute(REASON_IDS).scalars())


def event_ids(sync_engine: Engine) -> set[str]:
    return {event.event_id for event in events(sync_engine)}


def new_events(sync_engine: Engine, known: set[str]) -> list[Row]:
    return [event for event in events(sync_engine) if event.event_id not in known]
