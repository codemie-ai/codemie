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

"""Daily purge of integration gateway audit rows (EPMCDME-17376, AC10, R28)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from codemie.service.integration_gateway.lanes import LaneName

FROZEN_NOW = datetime(2026, 11, 19, 2, 0, tzinfo=UTC)
INTEGRATION_SETTING = "INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS"
FAST_SETTING = "INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS"


def _install(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    *,
    retention_days: int,
    fast_retention_days: int = 30,
    is_leader: bool = True,
    deleted_counts: tuple[int, ...] = (),
):
    """Each delete returns the next of `deleted_counts`, then 3 once they are used up."""
    from codemie.clients import postgres as pg
    from codemie.configs import config
    from codemie.repository import integration_gateway_audit_repository as repo_module
    from codemie.service.integration_audit import retention
    from codemie.utils import leader_lock as leader_lock_module

    monkeypatch.setattr(config, INTEGRATION_SETTING, retention_days)
    monkeypatch.setattr(config, FAST_SETTING, fast_retention_days)
    monkeypatch.setattr(pg.PostgresClient, "get_engine", classmethod(lambda cls: None))
    monkeypatch.setattr(retention, "audit_now", lambda: FROZEN_NOW)

    locks: list[int] = []
    deletes: list[tuple[LaneName, datetime, int | None]] = []
    commits: list[bool] = []
    counts = list(deleted_counts)

    @asynccontextmanager
    async def _lock(lock_id):
        locks.append(lock_id)
        yield is_leader

    monkeypatch.setattr(leader_lock_module, "async_leader_lock", _lock)

    class _Repo:
        def delete_older_than(self, cutoff, session, *, lane, limit=None):
            deletes.append((lane, cutoff, limit))
            return counts.pop(0) if counts else 3

    monkeypatch.setattr(repo_module, "IntegrationGatewayAuditRepository", _Repo)

    class _Session:
        def __init__(self, _engine):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def commit(self):
            commits.append(True)

    monkeypatch.setattr("sqlmodel.Session", _Session)

    retention.setup_retention_scheduler(app)
    return locks, deletes, commits


def _fire(app: FastAPI, monkeypatch: pytest.MonkeyPatch, *, retention_days: int = 365, **install):
    async def _scenario():
        state = _install(app, monkeypatch, retention_days=retention_days, **install)
        scheduler = app.state.integration_gateway_audit_retention_scheduler
        job = scheduler.get_job("integration_gateway_audit_retention_purge")
        assert job is not None
        try:
            await job.func()
        finally:
            scheduler.shutdown(wait=False)
        return state

    return asyncio.run(_scenario())


def test_purge_deletes_rows_older_than_retention_under_leader_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    from codemie.repository.integration_gateway_audit_repository import INTEGRATION_GATEWAY_AUDIT_PURGE_LOCK_ID

    locks, deletes, commits = _fire(FastAPI(), monkeypatch)

    assert locks == [INTEGRATION_GATEWAY_AUDIT_PURGE_LOCK_ID]
    assert deletes == [
        (LaneName.INTEGRATION, FROZEN_NOW - timedelta(days=365), None),
        (LaneName.FAST, FROZEN_NOW - timedelta(days=30), 5000),
    ]
    assert commits == [True, True]


def test_keeping_integration_rows_forever_still_purges_the_fast_lane_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    _locks, deletes, commits = _fire(FastAPI(), monkeypatch, retention_days=0, fast_retention_days=30)

    assert deletes == [(LaneName.FAST, FROZEN_NOW - timedelta(days=30), 5000)]
    assert commits == [True]


def test_a_lane_with_zero_retention_is_not_purged(monkeypatch: pytest.MonkeyPatch) -> None:
    _locks, deletes, _commits = _fire(FastAPI(), monkeypatch, retention_days=90, fast_retention_days=0)

    assert deletes == [(LaneName.INTEGRATION, FROZEN_NOW - timedelta(days=90), None)]


def test_fast_rows_are_deleted_and_committed_in_batches_until_a_short_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from codemie.service.integration_audit.retention import FAST_PURGE_BATCH_SIZE

    _locks, deletes, commits = _fire(FastAPI(), monkeypatch, retention_days=0, deleted_counts=(5000, 5000, 7))

    assert FAST_PURGE_BATCH_SIZE == 5000
    assert deletes == [(LaneName.FAST, FROZEN_NOW - timedelta(days=30), 5000)] * 3
    assert commits == [True] * 3


def test_non_leader_purges_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _locks, deletes, _commits = _fire(FastAPI(), monkeypatch, is_leader=False)

    assert deletes == []


def test_zero_retention_of_both_lanes_starts_no_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    _install(app, monkeypatch, retention_days=0, fast_retention_days=0)

    assert not hasattr(app.state, "integration_gateway_audit_retention_scheduler")


def test_default_retention_is_a_year() -> None:
    from codemie.configs.config import Config

    assert Config.model_fields["INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS"].default == 365


def test_default_fast_retention_is_a_month() -> None:
    from codemie.configs.config import Config

    assert Config.model_fields[FAST_SETTING].default == 30


@pytest.mark.parametrize("setting", [INTEGRATION_SETTING, FAST_SETTING])
def test_retention_days_are_bounded_so_the_cutoff_cannot_overflow(setting: str) -> None:
    from codemie.configs.config import Config

    metadata = Config.model_fields[setting].metadata
    assert any(getattr(m, "le", None) == 36500 for m in metadata)
    assert any(getattr(m, "ge", None) == 0 for m in metadata)


def _settings(monkeypatch: pytest.MonkeyPatch, **values: int):
    """A Config reading only `values` for the two retention settings: no env file, no environment override."""
    from codemie.configs.config import Config

    for setting in (INTEGRATION_SETTING, FAST_SETTING):
        monkeypatch.delenv(setting, raising=False)
    return Config(_env_file=None, **values)


@pytest.mark.parametrize(("integration", "fast"), [(365, 366), (7, 30), (365, 0), (1, 0)])
def test_config_rejects_fast_rows_outliving_integration_rows(
    monkeypatch: pytest.MonkeyPatch, integration: int, fast: int
) -> None:
    with pytest.raises(ValidationError, match=FAST_SETTING):
        _settings(monkeypatch, **{INTEGRATION_SETTING: integration, FAST_SETTING: fast})


@pytest.mark.parametrize(("integration", "fast"), [(365, 365), (365, 1), (0, 30), (0, 0), (0, 36500)])
def test_config_accepts_a_fast_retention_within_the_integration_one(
    monkeypatch: pytest.MonkeyPatch, integration: int, fast: int
) -> None:
    settings = _settings(monkeypatch, **{INTEGRATION_SETTING: integration, FAST_SETTING: fast})

    assert getattr(settings, FAST_SETTING) == fast


@pytest.mark.parametrize(("integration", "fast"), [(1, 1), (7, 7), (29, 29), (30, 30), (365, 30), (0, 30)])
def test_unset_fast_retention_never_exceeds_a_short_integration_one(
    monkeypatch: pytest.MonkeyPatch, integration: int, fast: int
) -> None:
    settings = _settings(monkeypatch, **{INTEGRATION_SETTING: integration})

    assert getattr(settings, FAST_SETTING) == fast


def test_no_feature_flag_is_consulted(monkeypatch: pytest.MonkeyPatch) -> None:
    from codemie.configs import config

    monkeypatch.setattr(config, "ACTIVITY_EVENTS_ENABLED", False, raising=False)
    monkeypatch.setattr(config, "MARKETPLACE_MANAGEMENT_ENABLED", False, raising=False)

    _locks, deletes, _commits = _fire(FastAPI(), monkeypatch)

    assert [lane for lane, _cutoff, _limit in deletes] == [LaneName.INTEGRATION, LaneName.FAST]


def test_retention_scheduler_lives_outside_main() -> None:
    import importlib.util

    from codemie.rest_api import main

    assert importlib.util.find_spec("codemie.service.integration_audit.retention") is not None
    assert not hasattr(main, "_setup_integration_gateway_audit_retention_scheduler")
    assert not hasattr(main, "_gateway_audit_now")
