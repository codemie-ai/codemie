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

"""Daily purge of integration gateway audit rows older than their lane's retention (0 = keep): the integration lane by
INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS, the fast lane by INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS."""

from __future__ import annotations

from datetime import datetime, timedelta, UTC

from fastapi import FastAPI

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.service.integration_gateway.lanes import LaneName

SCHEDULER_STATE_ATTR = "integration_gateway_audit_retention_scheduler"
PURGE_JOB_ID = "integration_gateway_audit_retention_purge"
FAST_PURGE_BATCH_SIZE = 5000
"""Fast-lane rows deleted per transaction: the lane writes far more rows than one delete should hold locks for."""


def audit_now() -> datetime:
    return datetime.now(UTC)


def setup_retention_scheduler(app: FastAPI) -> None:
    """Schedule the daily 02:00 UTC purge under the leader lock; start nothing when both lanes' retention is 0."""
    configured = {
        LaneName.INTEGRATION: config.INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS,
        LaneName.FAST: config.INTEGRATION_GATEWAY_FAST_AUDIT_RETENTION_DAYS,
    }
    retention_days = {lane: days for lane, days in configured.items() if days > 0}
    if not retention_days:
        return
    retention_label = ", ".join(f"{lane}={days} days" for lane, days in retention_days.items())

    from sqlmodel import Session

    from codemie.clients.postgres import PostgresClient
    from codemie.repository.integration_gateway_audit_repository import (
        INTEGRATION_GATEWAY_AUDIT_PURGE_LOCK_ID,
        IntegrationGatewayAuditRepository,
    )
    from codemie.utils.daily_purge import schedule_daily_purge

    def _purge() -> str:
        repository = IntegrationGatewayAuditRepository()
        total = 0
        with Session(PostgresClient.get_engine()) as session:
            for lane, days in retention_days.items():
                cutoff = audit_now() - timedelta(days=days)
                limit = FAST_PURGE_BATCH_SIZE if lane is LaneName.FAST else None
                while True:
                    deleted = repository.delete_older_than(cutoff, session, lane=lane, limit=limit)
                    session.commit()
                    total += deleted
                    if limit is None or deleted < limit:
                        break
        return f"[integration_gateway_audit] retention purge: deleted {total} row(s) ({retention_label})"

    schedule_daily_purge(
        app,
        state_attr=SCHEDULER_STATE_ATTR,
        job_id=PURGE_JOB_ID,
        lock_id=INTEGRATION_GATEWAY_AUDIT_PURGE_LOCK_ID,
        log_tag="[integration_gateway_audit]",
        purge=_purge,
    )
    logger.info(f"Integration gateway audit retention scheduler started ({retention_label}, runs daily at 02:00 UTC)")
