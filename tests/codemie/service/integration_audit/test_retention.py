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

"""The audit retention purge rides the shared leader-locked daily purge helper."""

from __future__ import annotations

import asyncio
import threading
from contextlib import asynccontextmanager

import pytest
from fastapi import FastAPI

from codemie.configs import config
from codemie.service.integration_audit import retention


def _arm(monkeypatch: pytest.MonkeyPatch, *, repo_factory):
    from codemie.clients import postgres as pg
    from codemie.repository import integration_gateway_audit_repository as repo_module
    from codemie.utils import leader_lock as leader_lock_module

    monkeypatch.setattr(config, "INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS", 30)
    monkeypatch.setattr(config, "INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS", 0)
    monkeypatch.setattr(pg.PostgresClient, "get_engine", classmethod(lambda cls: None))
    locks: list[int] = []

    @asynccontextmanager
    async def _lock(lock_id):
        locks.append(lock_id)
        yield True

    monkeypatch.setattr(leader_lock_module, "async_leader_lock", _lock)
    monkeypatch.setattr(repo_module, "IntegrationGatewayAuditRepository", repo_factory)

    class _Session:
        def __init__(self, _engine):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def commit(self):
            pass

    monkeypatch.setattr("sqlmodel.Session", _Session)
    return locks


def _fire(monkeypatch: pytest.MonkeyPatch, repo_factory):
    app = FastAPI()

    async def _scenario():
        locks = _arm(monkeypatch, repo_factory=repo_factory)
        retention.setup_retention_scheduler(app)
        scheduler = getattr(app.state, retention.SCHEDULER_STATE_ATTR)
        try:
            await scheduler.get_job(retention.PURGE_JOB_ID).func()
        finally:
            scheduler.shutdown(wait=False)
        return locks

    return asyncio.run(_scenario())


def test_the_purge_takes_the_audit_lock_and_deletes_in_a_worker_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    from codemie.repository.integration_gateway_audit_repository import INTEGRATION_GATEWAY_AUDIT_PURGE_LOCK_ID

    threads: list[int] = []

    class _Repo:
        def delete_older_than(self, cutoff, session, *, lane, limit=None):
            threads.append(threading.get_ident())
            return 1

    locks = _fire(monkeypatch, _Repo)

    assert locks == [INTEGRATION_GATEWAY_AUDIT_PURGE_LOCK_ID]
    assert threads and threads[0] != threading.get_ident()


def test_a_failing_purge_logs_only_the_exception_type_name(monkeypatch: pytest.MonkeyPatch) -> None:
    errors: list[str] = []
    monkeypatch.setattr("codemie.utils.daily_purge.logger.error", lambda msg, *a, **k: errors.append(msg))

    class _Repo:
        def delete_older_than(self, cutoff, session, *, lane, limit=None):
            raise RuntimeError("password=hunter2")

    _fire(monkeypatch, _Repo)

    assert errors == ["[integration_gateway_audit] retention purge failed: RuntimeError"]
