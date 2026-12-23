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
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie_acs.service.background_jobs import jobs, run_job
from codemie_acs.service.decision_log_queue import DecisionLogQueue
from codemie_acs.service.decision_log_writer import DecisionLogWriter

if TYPE_CHECKING:
    from apscheduler.schedulers.background import BackgroundScheduler
    from sqlalchemy.engine import Engine

JITTER_DIVISOR: Final = 10


class DecisionLogPipeline:
    def __init__(self) -> None:
        self.queue = DecisionLogQueue(config.ACS_DECISION_LOG_QUEUE_LIMIT)
        self._writer: DecisionLogWriter | None = None
        self._scheduler: BackgroundScheduler | None = None

    def start(self) -> None:
        if self._writer is not None:
            return
        engine = PostgresClient.get_engine()
        writer = DecisionLogWriter(self.queue, engine)
        writer.start()
        self._writer = writer
        atexit.register(self.stop)
        self._start_jobs(engine)

    def _start_jobs(self, engine: Engine) -> None:
        from apscheduler.schedulers.background import BackgroundScheduler

        scheduler = BackgroundScheduler()
        for job in jobs():
            seconds = int(job.interval.total_seconds())
            scheduler.add_job(
                run_job,
                "interval",
                args=(job, engine),
                id=job.name,
                seconds=seconds,
                jitter=seconds // JITTER_DIVISOR,
                next_run_time=datetime.now(UTC),
                misfire_grace_time=None,
                coalesce=True,
                max_instances=1,
            )
        scheduler.start()
        self._scheduler = scheduler

    def stop(self) -> None:
        if self._scheduler is not None:
            self._scheduler.shutdown(wait=False)
            self._scheduler = None
        if self._writer is not None:
            self._writer.stop()
            self._writer = None


pipeline = DecisionLogPipeline()
