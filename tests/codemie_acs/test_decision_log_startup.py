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

import atexit
import threading
from collections.abc import Callable
from functools import partialmethod
from typing import NamedTuple

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import text
from sqlalchemy.engine import Engine

from codemie.configs import config
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.bootstrap import STARTUP_FAILED_METRIC
from codemie_acs.repository import decision_log_store
from codemie_acs.repository.locks import ACS_LOCK_NAMESPACE, AcsLockKey
from codemie_acs.service import decision_log_writer, facade
from codemie_acs.service.background_jobs import SESSION_STALENESS
from codemie_acs.service.context import make_context
from codemie_acs.service.decision_log_pipeline import pipeline
from codemie_acs.service.decision_log_writer import THREAD_NAME
from codemie_acs.service.mode import AcsMode
from tests.codemie_acs.capture import metric_names, mode_reads, set_mode, statements
from tests.codemie_acs.conftest import seed_shipped_registry
from tests.codemie_acs.evidence_rows import (
    age_the_sessions,
    decision_event,
    gap_rows,
    scalar,
    session_rows,
    utc_now,
    wait_until,
)


def _writer_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == THREAD_NAME]


def _partition_exists(engine: Engine) -> bool:
    name = f"acs_decision_event_{utc_now():%Y_%m}"
    return scalar(engine, "SELECT to_regclass(:name) IS NOT NULL", name=name)


def _has_a_history_digest(engine: Engine) -> bool:
    return scalar(engine, "SELECT count(*) FROM acs_history_digest") > 0


@pytest.fixture
def fast_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(decision_log_writer, "FLUSH_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(decision_log_writer, "REFRESH_INTERVAL_SECONDS", 0.02)


@pytest.fixture
def paused_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(BackgroundScheduler, "start", partialmethod(BackgroundScheduler.start, paused=True))


@pytest.fixture
def failing_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(registry) -> None:
        raise RuntimeError("the registry cannot be written")

    monkeypatch.setattr("codemie_acs.service.registry.sync.sync", fail)


def test_a_legacy_pod_opens_no_session_and_leaves_no_gap_row(sync_engine: Engine, fast_writer, paused_jobs) -> None:
    bootstrap.run_startup_steps()
    with statements() as executed:
        wait_until(lambda: len(mode_reads(executed)) >= 3)
    pipeline.stop()

    assert session_rows(sync_engine) == []
    assert gap_rows(sync_engine) == []


def test_an_idle_pod_outside_legacy_shows_a_session(sync_engine: Engine, fast_writer, paused_jobs) -> None:
    set_mode(sync_engine, AcsMode.SHADOW)

    bootstrap.run_startup_steps()

    wait_until(lambda: len(session_rows(sync_engine)) == 1)
    first = session_rows(sync_engine)[0].last_seen_at
    wait_until(lambda: session_rows(sync_engine)[0].last_seen_at > first)


def test_a_pod_whose_startup_failed_in_legacy_records_the_events_after_the_mode_changes(
    partitioned: Engine, fast_writer, failing_sync
) -> None:
    seed_shipped_registry()
    bootstrap.run_startup_steps()
    set_mode(partitioned, AcsMode.ENFORCE)

    context = make_context(User(id="somebody", username="somebody", name="somebody"), "corr-1")
    facade.gate_decision(context, "data-source:import", "/v1/startup")

    wait_until(lambda: scalar(partitioned, "SELECT count(*) FROM acs_decision_event") == 1)
    assert len(session_rows(partitioned)) == 1


def test_the_jobs_do_not_wait_for_their_first_interval(sync_engine: Engine) -> None:
    bootstrap.run_startup_steps()

    wait_until(lambda: _partition_exists(sync_engine) and _has_a_history_digest(sync_engine))


def test_the_jobs_run_in_a_legacy_pod_whose_sync_failed(sync_engine: Engine, failing_sync) -> None:
    bootstrap.run_startup_steps()

    wait_until(lambda: _partition_exists(sync_engine) and _has_a_history_digest(sync_engine))


def test_a_writer_that_cannot_start_does_not_stop_a_legacy_pod(
    sync_engine: Engine, monkeypatch: pytest.MonkeyPatch, captured_logs
) -> None:
    def fail(writer) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(decision_log_writer.DecisionLogWriter, "start", fail)

    bootstrap.run_startup_steps()

    assert STARTUP_FAILED_METRIC in metric_names(captured_logs)


def _add_a_dead_session_and_an_open_gap(engine: Engine) -> None:
    with engine.begin() as connection:
        decision_log_store.insert_session(connection, "revision-under-test", utc_now())
        connection.execute(
            text(
                "INSERT INTO acs_evidence_gap (rule, row_table, row_key, window_starts_at, alarm_at) "
                "VALUES ('GAP_RULE', 'acs_member', 'member-1', now(), now())"
            )
        )
    age_the_sessions(engine, SESSION_STALENESS * 2)


def _both_gaps_are_handled(engine: Engine) -> bool:
    marked = scalar(engine, "SELECT metric_sent_at IS NOT NULL FROM acs_evidence_gap WHERE rule = 'GAP_RULE'")
    return marked and any(row.rule == "DECISION_LOG_WRITER" for row in gap_rows(engine))


class JobCase(NamedTuple):
    interval_seconds: int
    key: AcsLockKey
    has_run: Callable[[Engine], bool]


JOB_CASES = {
    "decision_log_partition": JobCase(3600, AcsLockKey.PARTITION, _partition_exists),
    "evidence_gap": JobCase(300, AcsLockKey.GAP, _both_gaps_are_handled),
    "history_digest": JobCase(61 * 60, AcsLockKey.HISTORY_DIGEST, _has_a_history_digest),
}


def test_each_job_has_its_interval_and_a_spread_and_does_its_work_only_while_no_other_pod_holds_its_lock_key(
    sync_engine: Engine, monkeypatch: pytest.MonkeyPatch, paused_jobs
) -> None:
    monkeypatch.setattr(config, "ACS_HISTORY_DIGEST_INTERVAL_MINUTES", 61)
    bootstrap.run_startup_steps()
    _add_a_dead_session_and_an_open_gap(sync_engine)

    scheduled = {job.id: job for job in pipeline._scheduler.get_jobs()}
    assert scheduled.keys() == JOB_CASES.keys()
    for job_id, case in JOB_CASES.items():
        job = scheduled[job_id]
        assert job.trigger.interval.total_seconds() == case.interval_seconds, job_id
        assert job.trigger.jitter == case.interval_seconds // 10, job_id

        with sync_engine.connect() as other_pod:
            lock = {"namespace": ACS_LOCK_NAMESPACE, "key": int(case.key)}
            other_pod.execute(text("SELECT pg_advisory_lock(:namespace, :key)"), lock)
            job.func(*job.args)
            assert not case.has_run(sync_engine), job_id
            other_pod.execute(text("SELECT pg_advisory_unlock(:namespace, :key)"), lock)

        job.func(*job.args)

        assert case.has_run(sync_engine), job_id


def test_startup_runs_one_writer_and_one_scheduler_and_its_exit_handler_stores_the_events_with_no_gap_row(
    partitioned: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    exit_handlers: list[Callable[[], object]] = []
    monkeypatch.setattr(atexit, "register", exit_handlers.append)
    bootstrap.run_startup_steps()
    scheduler = pipeline._scheduler
    bootstrap.run_startup_steps()

    assert len(_writer_threads()) == 1
    assert pipeline._scheduler is scheduler

    pipeline.queue.put(decision_event("exit-1", utc_now()))
    assert exit_handlers.count(pipeline.stop) == 1
    pipeline.stop()

    [session] = session_rows(partitioned)
    assert session.stopped_at is not None
    assert gap_rows(partitioned) == []
    assert scalar(partitioned, "SELECT count(*) FROM acs_decision_event") == 1
    assert _writer_threads() == []
    assert not scheduler.running
