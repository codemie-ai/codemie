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

from collections.abc import Callable

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DBAPIError

from codemie.clients.postgres import transactional_session
from codemie.core.exceptions import ExtendedHTTPException
from codemie_acs.service.codes import AcsDenialError
from codemie_acs.service.errors import AcsError
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.write_service import WriteScope
from tests.codemie_acs.capture import NO_OP_WRITE, Logged, check_failure_records
from tests.codemie_acs.write_rows import (
    HOLD_EXCLUSIVE_FENCE,
    REFUSE_EVENT_WRITES,
    DenyOverrideBlock,
    ModeSwitchHolder,
    WriteInThread,
    deny_override,
    event_ids,
    new_events,
    override_writers,
    reason_ids,
    request_context,
    run_preview,
    run_write,
    seed_world,
    wait_for_shared_fence,
)

READ_ONLY_MESSAGE = "Access control is read-only in the current mode."
READ_ONLY_HELP = "Native access changes are accepted after activation."
MODE_CHANGED_MESSAGE = "Access settings changed. Your change wasn't saved."
MODE_CHANGED_HELP = "Reload and try again."
OUTER_TRANSACTION_SITE = "write_service.outer_transaction"
BLOCK_SITE = "write_service.block"
BEGIN_READ_SITE = "write_service.transaction_time"
FRESH_READ_SITE = "write_service.fresh_mode_read"
SHORT_LOCK_TIMEOUT = text("SET LOCAL lock_timeout = '1s'")
DELETE_MODE = text("DELETE FROM acs_mode")
RENAME_MODE_TABLE = text("ALTER TABLE acs_mode RENAME TO acs_mode_gone")


def _refusal_of(call: Callable[[], object]) -> ExtendedHTTPException | None:
    try:
        call()
    except ExtendedHTTPException as error:
        return error
    return None


def _assert_read_only_refusal(
    sync_engine: Engine, block: DenyOverrideBlock, known: set[str], refusal: ExtendedHTTPException | None, case: str
) -> None:
    assert isinstance(refusal, AcsDenialError), case
    assert (refusal.code, refusal.details, refusal.message, refusal.help) == (
        409,
        {"acs_code": "read_only_mode"},
        READ_ONLY_MESSAGE,
        READ_ONLY_HELP,
    ), case
    assert block.calls == 0, case
    assert override_writers(sync_engine) == {}, case
    assert reason_ids(sync_engine) == set(), case
    assert new_events(sync_engine, known) == [], case


def _take_the_exclusive_fence(sync_engine: Engine) -> None:
    with sync_engine.begin() as connection:
        connection.execute(SHORT_LOCK_TIMEOUT)
        connection.execute(HOLD_EXCLUSIVE_FENCE)


def test_a_write_commits_with_its_event_and_releases_the_fence_and_a_refused_event_rolls_it_back(sync_engine):
    seed_world(sync_engine, AcsMode.ENFORCE)
    known = event_ids(sync_engine)
    block = deny_override()

    with request_context():
        returned = run_write(block)
    _take_the_exclusive_fence(sync_engine)

    written = new_events(sync_engine, known)
    assert returned == block.override_id
    assert block.calls == 1
    assert override_writers(sync_engine) == {block.override_id: "WRITE_SERVICE"}
    assert reason_ids(sync_engine) == {block.reason_id}
    assert [(event.table_name, event.reason_id) for event in written] == [("acs_override", block.reason_id)]

    with sync_engine.begin() as connection:
        connection.execute(REFUSE_EVENT_WRITES)
    refused = deny_override("refused-override")

    with request_context(), pytest.raises(DBAPIError, match="acs_history_event_refused"):
        run_write(refused)

    assert refused.calls == 1
    assert override_writers(sync_engine) == {block.override_id: "WRITE_SERVICE"}
    assert reason_ids(sync_engine) == {block.reason_id}


def test_a_write_and_a_preview_in_legacy_and_shadow_are_refused_without_waiting_for_the_fence(sync_engine):
    seed_world(sync_engine, AcsMode.LEGACY)

    for mode in (AcsMode.LEGACY, AcsMode.SHADOW):
        with ModeSwitchHolder(sync_engine, mode):
            pass
        known = event_ids(sync_engine)
        for name, call in (("write", run_write), ("preview", run_preview)):
            block = deny_override()
            with WriteInThread(block, call) as write, ModeSwitchHolder(sync_engine):
                write.start()
                refusal = _refusal_of(write.outcome)
            _assert_read_only_refusal(sync_engine, block, known, refusal, f"{name} in {mode}")


def _override_events(sync_engine: Engine, known: set[str]) -> list[str]:
    return [event.table_name for event in new_events(sync_engine, known) if event.table_name != "acs_mode"]


def test_a_switch_to_shadow_while_waiting_gives_mode_changed(sync_engine):
    seed_world(sync_engine, AcsMode.ENFORCE)
    known = event_ids(sync_engine)
    block = deny_override()

    with WriteInThread(block) as write:
        with ModeSwitchHolder(sync_engine, AcsMode.SHADOW) as holder:
            write.start()
            assert wait_for_shared_fence(sync_engine) == 1
            holder.release()
        with pytest.raises(AcsDenialError) as refusal:
            write.outcome()

    error = refusal.value
    assert (error.code, error.details, error.message, error.help) == (
        409,
        {"acs_code": "mode_changed"},
        MODE_CHANGED_MESSAGE,
        MODE_CHANGED_HELP,
    )
    assert block.calls == 0
    assert override_writers(sync_engine) == {}
    assert reason_ids(sync_engine) == set()
    assert _override_events(sync_engine, known) == []


def test_a_switch_to_enforce_while_waiting_lets_the_write_commit(sync_engine):
    seed_world(sync_engine, AcsMode.ACTIVATING)
    known = event_ids(sync_engine)
    block = deny_override()

    with WriteInThread(block) as write:
        with ModeSwitchHolder(sync_engine, AcsMode.ENFORCE) as holder:
            write.start()
            assert wait_for_shared_fence(sync_engine) == 1
            holder.release()
        returned = write.outcome()

    assert returned == block.override_id
    assert block.calls == 1
    assert override_writers(sync_engine) == {block.override_id: "WRITE_SERVICE"}
    assert reason_ids(sync_engine) == {block.reason_id}
    assert _override_events(sync_engine, known) == ["acs_override"]


def test_a_time_part_filled_in_shadow_keeps_the_write_read_only(sync_engine):
    seed_world(sync_engine, AcsMode.SHADOW)
    block = deny_override()

    with request_context() as context:
        with transactional_session() as session:
            session.execute(NO_OP_WRITE)
        with ModeSwitchHolder(sync_engine, AcsMode.ENFORCE) as holder:
            holder.release()
        known = event_ids(sync_engine)
        refusal = _refusal_of(lambda: run_write(block))

    assert context.time.value.mode is AcsMode.SHADOW
    _assert_read_only_refusal(sync_engine, block, known, refusal, "time part of shadow")


def _assert_check_failed(
    block: DenyOverrideBlock,
    captured_logs: list[Logged],
    site: str,
    step: str,
    call: Callable[[DenyOverrideBlock], object] = run_write,
) -> None:
    captured_logs.clear()
    refusal = _refusal_of(lambda: call(block))
    failures = [record.message for record in check_failure_records(captured_logs)]
    assert isinstance(refusal, AcsError), step
    assert (refusal.code, refusal.message) == (500, "Access check failed"), step
    assert len(failures) == 1, step
    assert f"site={site}," in failures[0], step


def test_a_write_without_a_readable_mode_or_its_own_transaction_is_refused(sync_engine, captured_logs):
    seed_world(sync_engine, AcsMode.ENFORCE, sync=False)
    known = event_ids(sync_engine)
    block = deny_override()

    _assert_check_failed(block, captured_logs, BEGIN_READ_SITE, "no request context")

    with request_context() as context:
        with transactional_session() as session:
            session.execute(NO_OP_WRITE)
            _assert_check_failed(block, captured_logs, OUTER_TRANSACTION_SITE, "open transaction")
        assert context.time.value.mode is AcsMode.ENFORCE

        for statement, step in ((DELETE_MODE, "missing mode row"), (RENAME_MODE_TABLE, "mode read error")):
            with sync_engine.begin() as connection:
                connection.execute(statement)
            _assert_check_failed(block, captured_logs, FRESH_READ_SITE, f"{step} after the fence")
            with request_context():
                _assert_check_failed(block, captured_logs, BEGIN_READ_SITE, f"{step} at the begin")

    assert block.calls == 0
    assert override_writers(sync_engine) == {}
    assert reason_ids(sync_engine) == set()
    assert new_events(sync_engine, known) == []


class CatchingBlock(DenyOverrideBlock):
    def __call__(self, scope: WriteScope) -> str:
        super().__call__(scope)
        try:
            super().__call__(scope)
        except DBAPIError:
            scope.session.rollback()
        return self.override_id


class SavepointBlock(DenyOverrideBlock):
    def __call__(self, scope: WriteScope) -> str:
        super().__call__(scope)
        try:
            with scope.session.begin_nested():
                super().__call__(scope)
        except DBAPIError:
            pass
        return self.override_id


class RealRollbackBlock(DenyOverrideBlock):
    def __call__(self, scope: WriteScope) -> str:
        super().__call__(scope)
        with transactional_session() as session:
            session.rollback()
        return self.override_id


class RealCommitBlock(DenyOverrideBlock):
    def __call__(self, scope: WriteScope) -> str:
        super().__call__(scope)
        with transactional_session() as session:
            session.commit()
            session.connection()
        return self.override_id


def _block[B: DenyOverrideBlock](block_class: type[B], override_id: str) -> B:
    source = deny_override(override_id)
    return block_class(source.override_id, source.reason_id, source.subject_id, source.permission_code)


def test_a_block_that_broke_or_ended_the_transaction_does_not_report_success(sync_engine, captured_logs):
    seed_world(sync_engine, AcsMode.ENFORCE)

    with request_context():
        for name, call in (("write", run_write), ("preview", run_preview)):
            for block_class in (CatchingBlock, RealRollbackBlock):
                case = f"{name} with {block_class.__name__}"
                block = _block(block_class, f"{name}-{block_class.__name__}")
                _assert_check_failed(block, captured_logs, BLOCK_SITE, case, call)
                assert override_writers(sync_engine) == {}, case
        for name, call in (("write", run_write), ("preview", run_preview)):
            block = _block(RealCommitBlock, f"{name}-commit")
            _assert_check_failed(block, captured_logs, BLOCK_SITE, f"{name} with a commit", call)


def test_a_block_that_catches_an_error_in_a_savepoint_saves_the_rest(sync_engine):
    seed_world(sync_engine, AcsMode.ENFORCE)
    block = _block(SavepointBlock, "savepoint-override")

    with request_context():
        returned = run_write(block)

    assert (returned, block.calls) == (block.override_id, 2)
    assert override_writers(sync_engine) == {block.override_id: "WRITE_SERVICE"}
