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

"""Fires `_setup_activity_events_retention_scheduler`'s job body (CR-001).

Every other activity-events test calls `delete_older_than` directly on the repository; none of
them exercise the glue in `main.py` that wires the scheduler to it and formats the returned counts
dict into the nightly log line. A regression there (an argument mismatch, or an exception while
formatting the dict) is caught by the job's own broad `except Exception` and merely logged — the
purge would silently stop running in production with every other test still green. These tests
fire `scheduler.get_job(...).func()` directly, mirroring
`tests/codemie/service/marketplace_management/test_audit_retention_job.py`.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any

import pytest
from fastapi import FastAPI


@pytest.fixture
def app() -> FastAPI:
    return FastAPI()


def _run_one_purge(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_leader: bool,
    raises: bool = False,
) -> list[tuple[str, Any]]:
    """Arm the scheduler and fire its job once, inside a single event loop.

    `AsyncIOScheduler.start()` binds to the running loop, so installing and firing have to share
    one -- otherwise a later test in the module starts a scheduler against a loop `asyncio.run`
    has already closed.
    """

    async def _scenario() -> list[tuple[str, Any]]:
        calls = _install(app, monkeypatch, is_leader=is_leader, raises=raises)
        scheduler = app.state.activity_events_retention_scheduler
        job = scheduler.get_job("activity_events_retention_purge")
        assert job is not None, "the purge was never scheduled"
        try:
            await job.func()
        finally:
            scheduler.shutdown(wait=False)
        return calls

    return asyncio.run(_scenario())


def test_a_non_leader_pod_purges_nothing(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every pod runs the scheduler; exactly one of them may run delete_older_than."""
    calls = _run_one_purge(app, monkeypatch, is_leader=False)

    assert calls == [], f"a follower pod issued a purge: {calls}"


def test_the_leader_invokes_delete_older_than_and_commits(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scheduler must call delete_older_than(now, session), commit, and consume the returned
    counts dict in the log line without raising -- the wiring CR-001 found untested."""
    calls = _run_one_purge(app, monkeypatch, is_leader=True)

    assert [name for name, _arg in calls] == ["delete_older_than", "commit"]


def test_a_failing_purge_does_not_take_the_scheduler_down(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    """One bad night must not stop every later purge: the job body swallows and logs."""
    calls = _run_one_purge(app, monkeypatch, is_leader=True, raises=True)

    assert [name for name, _arg in calls] == ["delete_older_than"]  # never reached commit


def test_scheduler_starts_when_domain_policy_active_despite_global_disabled(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scheduler starts when global default <= 0 but at least one domain policy is active (> 0)."""
    from unittest.mock import MagicMock
    from codemie.configs import config
    from codemie.rest_api import main

    monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS", 0)  # Global disabled
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {"budget_management": 90})
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {})

    # Mock the AsyncIOScheduler to avoid event loop issues when tests run together
    mock_scheduler = MagicMock()
    monkeypatch.setattr("apscheduler.schedulers.asyncio.AsyncIOScheduler", lambda: mock_scheduler)

    main._setup_activity_events_retention_scheduler(app)

    assert hasattr(
        app.state, "activity_events_retention_scheduler"
    ), "Scheduler should start when domain policy is active"


def test_scheduler_starts_when_event_type_policy_active_despite_global_disabled(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scheduler starts when global default <= 0 but at least one event-type policy is active (> 0)."""
    from unittest.mock import MagicMock
    from codemie.configs import config
    from codemie.rest_api import main

    monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS", -1)  # Global disabled
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {})
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {"user.login": 30})

    # Mock the AsyncIOScheduler to avoid event loop issues when tests run together
    mock_scheduler = MagicMock()
    monkeypatch.setattr("apscheduler.schedulers.asyncio.AsyncIOScheduler", lambda: mock_scheduler)

    main._setup_activity_events_retention_scheduler(app)

    assert hasattr(
        app.state, "activity_events_retention_scheduler"
    ), "Scheduler should start when event-type policy is active"


@pytest.mark.parametrize("default_days", [0, -1])
def test_scheduler_does_not_start_when_all_policies_inactive(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch, default_days: int
) -> None:
    """Scheduler does not start when global <= 0 and all domain/event-type values are 0 or absent."""
    from codemie.configs import config
    from codemie.rest_api import main

    monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS", default_days)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {"budget_management": 0})
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {"user.login": 0})

    main._setup_activity_events_retention_scheduler(app)

    assert not hasattr(
        app.state, "activity_events_retention_scheduler"
    ), "Scheduler should not start when all policies say 'keep forever' (0) or are disabled"


def _install(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    *,
    is_leader: bool,
    raises: bool = False,
) -> list[tuple[str, Any]]:
    """Arm the scheduler with a stubbed leader lock, engine and repository."""
    from codemie.clients import postgres as pg
    from codemie.configs import config
    from codemie.rest_api import main
    from codemie.service.activity import activity_repository
    from codemie.utils import leader_lock as leader_lock_module

    monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", True)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS", 90)
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {})
    monkeypatch.setattr(config, "ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {})
    monkeypatch.setattr(pg.PostgresClient, "get_engine", classmethod(lambda cls: None))

    @asynccontextmanager
    async def _lock(_lock_id):
        yield is_leader

    monkeypatch.setattr(leader_lock_module, "async_leader_lock", _lock)

    calls: list[tuple[str, Any]] = []

    class _Repo:
        def delete_older_than(self, now, session):  # noqa: ANN001
            calls.append(("delete_older_than", now))
            if raises:
                raise RuntimeError("database went away")
            return {"budget_management": 3, "user_management": 7}, {"user.login": 7}

    monkeypatch.setattr(activity_repository, "activity_event_repository", _Repo())

    class _Session:
        def __init__(self, _engine):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def commit(self):
            calls.append(("commit", None))

    monkeypatch.setattr("sqlmodel.Session", _Session)

    main._setup_activity_events_retention_scheduler(app)
    return calls
