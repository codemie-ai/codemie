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

"""Internal alerts endpoint of the integration gateway: platform refusals become `alert` audit rows.

No auth dependency: the listener's mTLS is the caller check. A batch is written in one strict call, all or nothing.
Logs carry ids and kinds only; a destination can carry query values and is never logged.
The body is the contract's `alerts.schema.json` (AR-8); only a schema violation is refused (422). An alert's
`caller_kind` names a caller kind; one that names none is the registry's alerts default. A kind the registry does not
know (or none at all, recorded as `unknown`) is still recorded as sent, with the row attribute
`caller_kind_registered=false` and a warning (AR-17): version skew must not lose the record of a platform refusal.
Kind-specific fields (`sandbox_provider`, `sandbox_scope`, `sandbox_name`) are row attributes.
Rows are built by the core's `audit_record`.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.service.integration_audit.sink import ALERT_MAX_IN_FLIGHT
from codemie.service.integration_gateway.audit import audit_record
from codemie.service.integration_gateway.callers import CallerKinds
from codemie.service.integration_gateway.decide import DECIDE_BUDGET_SECONDS
from codemie.service.integration_gateway.seams import AuditCaller, AuditRecord, AuditSink
from codemie.service.integration_gateway.urls import url_for_audit

MAX_ALERTS = 100
UNKNOWN_CALLER_KIND = "unknown"
MAX_CLOCK_SKEW = timedelta(minutes=5)
"""How far ahead of the server's clock a posted alert time may be before the server's time is stored instead."""


class AlertItem(BaseModel):
    model_config = ConfigDict(extra="ignore")

    time: datetime
    platform: Annotated[str, Field(max_length=64)]
    sandbox_provider: Annotated[str | None, Field(max_length=253)] = None
    sandbox_scope: Annotated[str | None, Field(max_length=253)] = None
    sandbox_name: Annotated[str | None, Field(max_length=253)] = None
    kind: Annotated[str, Field(max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")]
    destination: Annotated[str, Field(max_length=2048)]
    request_id: Annotated[str | None, Field(max_length=128)] = None
    caller_kind: Annotated[str | None, Field(max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")] = None


class AlertsBody(BaseModel):
    alerts: Annotated[list[AlertItem], Field(min_length=1, max_length=MAX_ALERTS)]


def _rfc3339(value: datetime) -> str:
    """A naive time is taken as UTC, so every stored time carries an offset."""
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def _row_time(posted: datetime, now: datetime) -> datetime | None:
    """The posted time when it lies in [now - retention, now + skew], else None: the server's time is stored."""
    posted = posted if posted.tzinfo else posted.replace(tzinfo=UTC)
    retention_days = config.INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS
    too_old = retention_days > 0 and posted < now - timedelta(days=retention_days)
    return None if too_old or posted > now + MAX_CLOCK_SKEW else posted


def _destination_for_audit(destination: str) -> str:
    """The destination without its fragment, in the audit form of `url_for_audit` (no userinfo, query values masked)."""
    return url_for_audit(destination.partition("#")[0], "", True)


def _record(item: AlertItem, caller_kind: str, registered: bool, now: datetime) -> AuditRecord:
    attributes = {"platform": item.platform}
    if not registered:
        attributes["caller_kind_registered"] = "false"
    for key in ("sandbox_provider", "sandbox_scope", "sandbox_name"):
        value = getattr(item, key)
        if value is not None:
            attributes[key] = value
    row_time = _row_time(item.time, now)
    if row_time is None:
        attributes["reported_time"] = _rfc3339(item.time)
    return audit_record(
        "alert",
        time=_rfc3339(row_time or now),
        source="platform",
        caller=AuditCaller(kind=caller_kind, iss=None, sub=None, principal=None, attributes=attributes),
        url=_destination_for_audit(item.destination),
        request_id=item.request_id,
        reason=item.kind,
    )


def _caller_kind(item: AlertItem, kinds: CallerKinds) -> tuple[str, bool]:
    """The alert's caller kind (sent, else the registry's alerts default, else `unknown`) and whether it is registered;
    an unregistered one is logged."""
    kind = item.caller_kind or kinds.alerts_default
    if kind is not None and kinds.registered(kind):
        return kind, True
    kind = kind or UNKNOWN_CALLER_KIND
    logger.warning(f"Integration gateway alert caller kind not registered: caller_kind={kind}")
    return kind, False


def make_alerts_router(
    sink: AuditSink, kinds: CallerKinds, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
) -> APIRouter:
    router = APIRouter(tags=["integration-gateway"])
    slots = asyncio.Semaphore(ALERT_MAX_IN_FLIGHT)

    @router.post("/v1/integration-gateway/alerts", include_in_schema=False)
    async def alerts(body: AlertsBody) -> Response:
        if slots.locked():  # never wait for a slot: the forwarder retries
            return Response(status_code=503)
        async with slots:
            now = clock()
            records = [_record(item, *_caller_kind(item, kinds), now) for item in body.alerts]
            for record in records:
                logger.warning(
                    f"Integration gateway alert id={record.id} kind={record.reason} request_id={record.request_id}"
                )
            try:
                await sink.record(records, strict=True, deadline=time.monotonic() + DECIDE_BUDGET_SECONDS)
            except Exception as exc:  # noqa: BLE001 - the answer is 503 whatever the store raised
                logger.warning(f"Integration gateway alerts not written error_type={type(exc).__name__}")
                return Response(status_code=503)
        return Response(status_code=202)

    return router
