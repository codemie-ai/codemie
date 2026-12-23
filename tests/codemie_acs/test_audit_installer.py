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

from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from codemie.clients.postgres import PostgresClient, get_session, transactional_session
from codemie.configs import config
from codemie.rest_api.security.user import User
from codemie_acs.service.audit_values import recorded_time
from codemie_acs.service.context import (
    AcsContext,
    make_context,
    reset_request_context,
    set_request_context,
)
from codemie_acs.service.registry import sync as registry_sync
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from tests.codemie_acs.capture import (
    SETTING_NAMES,
    mode_reads,
    settings_at_a_write,
    settings_at_a_write_async,
    statements,
)

FIRST = User(id="first", username="first", name="First")
SECOND = User(id="second", username="second", name="Second")
CALLER = User(id="caller", username="caller", name="Caller")
PID_QUERY = text("SELECT pg_backend_pid()")
WRITE = text("UPDATE acs_mode SET epoch = epoch")
NO_SETTINGS = dict.fromkeys(SETTING_NAMES)
FIRST_SETTINGS = {
    **NO_SETTINGS,
    "acs.actor_id": "caller",
    "acs.subject_id": "first",
    "acs.correlation_id": "corr-1",
    "acs.channel": "user_token",
    "acs.epoch": "1",
}
SECOND_SETTINGS = {
    **FIRST_SETTINGS,
    "acs.actor_id": "second",
    "acs.subject_id": "second",
    "acs.correlation_id": "corr-2",
}


@contextmanager
def _request(context: AcsContext | None) -> Iterator[None]:
    token = set_request_context(context)
    try:
        yield
    finally:
        reset_request_context(token)


def _first_context() -> AcsContext:
    return make_context(FIRST, "corr-1", caller=CALLER)


def _second_context() -> AcsContext:
    return make_context(SECOND, "corr-2")


def _installer_statements(executed: list[str]) -> list[str]:
    return [s for s in executed if "set_config" in s]


@pytest.fixture
def dedicated_engine():
    engine = PostgresClient.create_dedicated_engine(1)
    yield engine
    engine.dispose()


def _read(engine, caller: str) -> tuple[dict[str, str | None], int]:
    opened = Session(engine) if caller == "session" else engine.begin()
    with opened as target:
        return settings_at_a_write(target), target.execute(PID_QUERY).scalar_one()


def test_each_sync_engine_shows_only_the_settings_of_the_current_context(dedicated_engine):
    engines = {"application": PostgresClient.get_engine(), "dedicated": dedicated_engine}
    expected = [(_first_context, FIRST_SETTINGS, 1), (_second_context, SECOND_SETTINGS, 1), (None, NO_SETTINGS, 0)]

    for name, engine in engines.items():
        for caller in ("session", "begin"):
            pids = set()
            for make, seen_settings, entries in expected:
                case = f"{name} engine, {caller}, actor {seen_settings['acs.actor_id']}"
                with _request(make and make()), statements() as executed:
                    seen, pid = _read(engine, caller)
                pids.add(pid)
                assert seen == seen_settings, case
                assert len(_installer_statements(executed)) == entries, case
                assert len(mode_reads(executed)) == entries, case
            assert len(pids) == 1, f"{name} engine, {caller}"


def test_the_first_writing_transaction_of_a_request_installs_and_reads_the_mode_in_one_statement():
    engine = PostgresClient.get_engine()

    with _request(_first_context()):
        with statements() as first, engine.begin() as connection:
            connection.execute(WRITE)
        with statements() as second, engine.begin() as connection:
            connection.execute(WRITE)

    assert len(first) - 1 == len(_installer_statements(first)) == len(mode_reads(first)) == 1
    assert len(second) - 1 == len(_installer_statements(second)) == 1
    assert mode_reads(second) == []


def test_each_writing_transaction_without_a_time_part_installs_and_reads_the_mode_in_one_statement():
    engine = PostgresClient.get_engine()

    with _request(make_context(FIRST, "corr-1", stream=True)), statements() as executed:
        for _ in range(2):
            with engine.begin() as connection:
                connection.execute(WRITE)

    assert len(executed) - 2 == len(_installer_statements(executed)) == len(mode_reads(executed)) == 2


def test_two_first_writing_transactions_across_a_mode_switch_share_one_epoch(sync_engine):
    engine = PostgresClient.get_engine()
    context = _first_context()
    switched = []

    def switch_and_begin_another(*_):
        if switched:
            return
        switched.append(True)
        with sync_engine.begin() as connection:
            connection.execute(text("UPDATE acs_mode SET epoch = 2"))
        with engine.begin() as other:
            switched.append(settings_at_a_write(other)["acs.epoch"])

    with _request(context):
        event.listen(engine, "after_cursor_execute", switch_and_begin_another)
        try:
            with engine.begin() as connection:
                seen = settings_at_a_write(connection)
                recorded = recorded_time(connection)
        finally:
            event.remove(engine, "after_cursor_execute", switch_and_begin_another)

    assert switched == [True, "2"]
    assert seen == {**FIRST_SETTINGS, "acs.epoch": "2"}
    assert recorded == context.time.value


def test_a_rollback_starts_with_new_settings_and_a_savepoint_keeps_them(dedicated_engine):
    with dedicated_engine.connect() as connection:
        with _request(_first_context()):
            first = settings_at_a_write(connection)
            connection.rollback()
        with _request(_second_context()):
            second = settings_at_a_write(connection)
            with connection.begin_nested() as savepoint:
                inside = settings_at_a_write(connection)
                savepoint.rollback()
            after = settings_at_a_write(connection)

    assert first == FIRST_SETTINGS
    assert second == inside == after == SECOND_SETTINGS


def test_nested_get_session_calls_in_one_transactional_session_see_one_set():
    with _request(_first_context()), statements() as executed, transactional_session() as owner:
        outer = settings_at_a_write(owner)
        with get_session() as inner:
            joined = settings_at_a_write(inner)
            with get_session() as innermost:
                deepest = settings_at_a_write(innermost)

    assert outer == joined == deepest == FIRST_SETTINGS
    assert len(_installer_statements(executed)) == 1


def test_registry_sync_transaction_carries_registry_sync_and_system(monkeypatch):
    seen: list[dict[str, str | None]] = []
    take_lock = registry_sync.xact_lock

    def spy(connection, key):
        seen.append(settings_at_a_write(connection))
        take_lock(connection, key)

    monkeypatch.setattr(registry_sync, "xact_lock", spy)

    registry_sync.sync(SHIPPED_REGISTRY)

    assert len(seen) == 1
    assert (seen[0]["acs.actor_id"], seen[0]["acs.subject_id"], seen[0]["acs.channel"]) == (
        "registry-sync",
        "registry-sync",
        "system",
    )
    assert seen[0]["acs.correlation_id"]
    assert seen[0]["acs.epoch"] == "1"


async def _read_async(engine, caller: str) -> tuple[dict[str, str | None], int]:
    async with AsyncSession(engine) if caller == "session" else engine.begin() as target:
        return await settings_at_a_write_async(target), (await target.execute(PID_QUERY)).scalar_one()


async def _assert_async_engine_follows_the_context(name: str, engine, caller: str = "session") -> None:
    pids = set()
    for make, expected in ((_first_context, FIRST_SETTINGS), (_second_context, SECOND_SETTINGS), (None, NO_SETTINGS)):
        case = f"{name} engine, {caller}, actor {expected['acs.actor_id']}"
        with _request(make and make()), statements() as executed:
            seen, pid = await _read_async(engine, caller)
        pids.add(pid)
        assert seen == expected, case
        assert len(mode_reads(executed)) == (0 if make is None else 1), case
    assert len(pids) == 1, f"{name} engine, {caller}"


@pytest.mark.asyncio
async def test_each_async_engine_shows_only_the_settings_of_the_current_context(
    monkeypatch, hosted_engine, named_async_engine
):
    await _assert_async_engine_follows_the_context("hosted", hosted_engine)
    core_engines = (PostgresClient._engines, PostgresClient._async_engines, PostgresClient._ledger_async_engines)
    assert core_engines == ({}, {}, {}), "a hosted transaction built a core engine"

    monkeypatch.setattr(config, "SPEND_LEDGER_POOL_SIZE", 1)
    application = PostgresClient.get_async_engine()
    await _assert_async_engine_follows_the_context("application", application)
    await _assert_async_engine_follows_the_context("application", application, "begin")
    await _assert_async_engine_follows_the_context("ledger", PostgresClient.get_ledger_async_engine())
    await _assert_async_engine_follows_the_context("named", named_async_engine)
