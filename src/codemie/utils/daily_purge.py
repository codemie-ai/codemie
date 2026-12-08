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

"""A daily cron job that purges rows under the cluster-wide leader lock, so N pods do not all purge at once."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

from fastapi import FastAPI

from codemie.configs.logger import logger

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

DEFAULT_PURGE_CRON = "0 2 * * *"


def schedule_daily_purge(  # noqa: PLR0913 - explicit collaborators and keyword options, no natural parameter object
    app: FastAPI,
    *,
    state_attr: str,
    job_id: str,
    lock_id: int,
    log_tag: str,
    purge: Callable[[], str],
    cron: str = DEFAULT_PURGE_CRON,
    failure_exc_info: bool = False,
) -> AsyncIOScheduler:
    """Start a scheduler running `purge` daily (UTC) under advisory lock `lock_id` and keep it on `app.state`.

    `purge` is sync and runs in a worker thread; it returns the success log message. A failure is logged and
    swallowed so one bad night does not stop later runs: by default only the exception type name (the message may carry
    secrets), with `failure_exc_info` the message and the traceback.
    """
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger

    from codemie.utils import leader_lock

    async def _job() -> None:
        async with leader_lock.async_leader_lock(lock_id) as acquired:
            if not acquired:
                logger.info(f"{log_tag} retention purge: not the leader, skipping")
                return
            try:
                logger.info(await asyncio.to_thread(purge))
            except Exception as exc:
                detail = str(exc) if failure_exc_info else type(exc).__name__
                logger.error(f"{log_tag} retention purge failed: {detail}", exc_info=failure_exc_info)

    scheduler = AsyncIOScheduler()
    scheduler.add_job(_job, CronTrigger.from_crontab(cron, timezone="UTC"), id=job_id, replace_existing=True)
    scheduler.start()
    setattr(app.state, state_attr, scheduler)
    return scheduler
