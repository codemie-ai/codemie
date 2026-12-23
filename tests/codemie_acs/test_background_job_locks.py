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

from codemie_acs.repository import locks
from codemie_acs.service.background_jobs import jobs, run_job


@pytest.mark.parametrize(
    ("name", "table"),
    [
        ("decision_log_partition", "acs_decision_event"),
        ("evidence_gap", "acs_writer_session"),
        ("evidence_gap", "acs_evidence_gap"),
        ("history_digest", "acs_history_digest"),
    ],
)
def test_a_job_gives_up_on_a_locked_table(
    name: str, table: str, sync_engine: Engine, alarms: Callable[[], list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(locks, "JOB_LOCK_TIMEOUT_MS", 100)
    [job] = [job for job in jobs() if job.name == name]
    with sync_engine.connect() as holder:
        holder.execute(text("SET LOCAL idle_in_transaction_session_timeout = '5s'"))
        holder.execute(text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))

        run_job(job, sync_engine)

        holder.rollback()
    assert alarms()
