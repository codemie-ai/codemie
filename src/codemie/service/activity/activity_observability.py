# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0

"""Prometheus-bridged metrics for activity-event save failures.

budget_management-only (AR-2/D10): the repository gates every call to
`record_save_failure` on `event.domain == ActivityDomain.BUDGET_MANAGEMENT` and wraps
the call in `contextlib.suppress(Exception)`, so a fault in this module itself can
never block or roll back the underlying business write. Mirrors
`hosted_applications/observability.py`'s `HostedRequestMonitoring`/`hosted_request_monitoring()`
shape, including the injectable-`meter` constructor, for the same `InMemoryMetricReader` testability.
"""

from __future__ import annotations

from functools import lru_cache

from opentelemetry import metrics


class ActivityEventMonitoring:
    def __init__(self, meter=None):
        meter = meter or metrics.get_meter("codemie-business-metrics")
        self.save_failures = meter.create_counter(
            "activity_events_save_failures",
            description="Audit-event save failures, by domain and event_type (budget_management only)",
        )

    def record_save_failure(self, domain: str, event_type: str) -> None:
        self.save_failures.add(1, {"domain": domain, "event_type": event_type})


@lru_cache(maxsize=1)
def activity_event_monitoring() -> ActivityEventMonitoring:
    return ActivityEventMonitoring()
