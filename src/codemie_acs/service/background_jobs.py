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
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Final, NamedTuple

from sqlalchemy.engine import Engine

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.utils.leader_lock import LeaderLockContext
from codemie_acs.repository.decision_log_partitions import ensure_partitions
from codemie_acs.repository.decision_log_sessions import close_dead_sessions, mark_alarmed, open_unalarmed_gap_rows
from codemie_acs.repository.decision_log_store import insert_gap_row
from codemie_acs.repository.locks import ACS_LOCK_NAMESPACE, AcsLockKey, job_transaction
from codemie_acs.repository.sqlstate import sqlstate_of
from codemie_acs.service.alarm import alarm
from codemie_acs.service.history_digest import history_digest_job
from codemie_acs.service.system_context import system_context

PARTITION_INTERVAL: Final = timedelta(hours=1)
GAP_INTERVAL: Final = timedelta(minutes=5)
SESSION_STALENESS: Final = timedelta(minutes=2)
JOB_FAILED_EVENT: Final = "job_failed"
PARTITION_FAILED_EVENT: Final = "decision_log_partition_create_failed"
GAP_OPEN_EVENT: Final = "evidence_gap_open"


class Job(NamedTuple):
    name: str
    lock: AcsLockKey
    interval: timedelta
    work: Callable[[Engine], None]


def jobs() -> tuple[Job, ...]:
    digest_interval = timedelta(minutes=config.ACS_HISTORY_DIGEST_INTERVAL_MINUTES)
    return (
        Job("decision_log_partition", AcsLockKey.PARTITION, PARTITION_INTERVAL, partition_job),
        Job("evidence_gap", AcsLockKey.GAP, GAP_INTERVAL, gap_job),
        Job(
            "history_digest",
            AcsLockKey.HISTORY_DIGEST,
            digest_interval,
            partial(history_digest_job, interval=digest_interval),
        ),
    )


def run_job(job: Job, engine: Engine) -> None:
    try:
        with LeaderLockContext(lock_key=(ACS_LOCK_NAMESPACE, int(job.lock)), engine=engine) as lock:
            if lock.acquired:
                with system_context("acs-jobs"):
                    job.work(engine)
    except Exception as error:
        alarm(JOB_FAILED_EVENT, job=job.name, error_type=type(error).__name__, sqlstate=sqlstate_of(error))


def partition_job(engine: Engine) -> None:
    with job_transaction(engine) as connection:
        failed = ensure_partitions(connection, datetime.now(UTC).date())
    for partition, sqlstate in failed.items():
        alarm(PARTITION_FAILED_EVENT, partition=partition, sqlstate=sqlstate)


def gap_job(engine: Engine) -> None:
    try:
        _record_dead_writers(engine)
    finally:
        _alarm_open_gaps(engine)


def _record_dead_writers(engine: Engine) -> None:
    with job_transaction(engine) as connection:
        dead = close_dead_sessions(connection, SESSION_STALENESS)
        for session in dead:
            insert_gap_row(connection, session.session_id, session.gap_starts_at, session.gap_ends_at, count=None)
    for session in dead:
        logger.warning(f"acs_decision_log_writer_stale: session_id={session.session_id}, domain=acs")


def _alarm_open_gaps(engine: Engine) -> None:
    with job_transaction(engine) as connection:
        rows = open_unalarmed_gap_rows(connection)
        for row in rows:
            alarm(GAP_OPEN_EVENT, gap_id=row.gap_id, table=row.row_table, key=row.row_key)
        mark_alarmed(connection, [row.gap_id for row in rows])
