# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""The leader-locked daily purge helper shared by the retention jobs."""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI

from codemie.utils import daily_purge
from codemie.utils import leader_lock as leader_lock_module

LOCK_ID = 424242
JOB_ID = "daily_purge_test_job"
STATE_ATTR = "daily_purge_test_scheduler"


def _schedule_and_fire(app, monkeypatch, *, purge, is_leader=True, **schedule):
    locks: list[int] = []

    @asynccontextmanager
    async def _lock(lock_id):
        locks.append(lock_id)
        yield is_leader

    monkeypatch.setattr(leader_lock_module, "async_leader_lock", _lock)

    async def _scenario():
        daily_purge.schedule_daily_purge(
            app,
            state_attr=STATE_ATTR,
            job_id=JOB_ID,
            lock_id=LOCK_ID,
            log_tag="[test_purge]",
            purge=purge,
            **schedule,
        )
        scheduler = getattr(app.state, STATE_ATTR)
        job = scheduler.get_job(JOB_ID)
        assert job is not None
        try:
            await job.func()
        finally:
            scheduler.shutdown(wait=False)

    asyncio.run(_scenario())
    return locks


def test_the_job_is_registered_with_its_cron_and_lock_and_runs_under_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[int] = []
    app = FastAPI()

    locks = _schedule_and_fire(app, monkeypatch, purge=lambda: ran.append(1) or "done", cron="30 2 * * *")

    assert locks == [LOCK_ID]
    assert ran == [1]


def test_the_cron_defaults_to_two_oclock_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    seen: dict[str, str] = {}

    async def _scenario():
        daily_purge.schedule_daily_purge(
            app, state_attr=STATE_ATTR, job_id=JOB_ID, lock_id=LOCK_ID, log_tag="[t]", purge=lambda: "x"
        )
        scheduler = getattr(app.state, STATE_ATTR)
        try:
            seen["trigger"] = str(scheduler.get_job(JOB_ID).trigger)
        finally:
            scheduler.shutdown(wait=False)

    asyncio.run(_scenario())

    assert "hour='2'" in seen["trigger"] and "minute='0'" in seen["trigger"]


def test_the_purge_runs_in_a_worker_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[int] = []
    main_thread = threading.get_ident()

    _schedule_and_fire(
        monkeypatch=monkeypatch, app=FastAPI(), purge=lambda: threads.append(threading.get_ident()) or "x"
    )

    assert threads and threads[0] != main_thread


def test_a_non_leader_does_not_purge(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[int] = []

    _schedule_and_fire(FastAPI(), monkeypatch, purge=lambda: ran.append(1) or "x", is_leader=False)

    assert ran == []


def test_a_failure_logs_only_the_type_name_by_default_and_is_swallowed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    errors: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        daily_purge.logger, "error", lambda msg, *a, exc_info=False, **k: errors.append((msg, bool(exc_info)))
    )

    def _boom() -> str:
        raise ValueError("secret detail")

    _schedule_and_fire(FastAPI(), monkeypatch, purge=_boom)

    assert errors == [("[test_purge] retention purge failed: ValueError", False)]


def test_a_failure_keeps_the_message_and_traceback_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    errors: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        daily_purge.logger, "error", lambda msg, *a, exc_info=False, **k: errors.append((msg, bool(exc_info)))
    )

    def _boom() -> str:
        raise ValueError("detail")

    _schedule_and_fire(FastAPI(), monkeypatch, purge=_boom, failure_exc_info=True)

    assert errors == [("[test_purge] retention purge failed: detail", True)]
