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

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from codemie.service.activity.activity_observability import ActivityEventMonitoring


def test_failure_counter_carries_only_domain_and_event_type():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monitoring = ActivityEventMonitoring(meter=provider.get_meter("activity-test"))
    monitoring.record_save_failure("budget_management", "budget.created")
    points = next(
        m.data.data_points
        for r in reader.get_metrics_data().resource_metrics
        for s in r.scope_metrics
        for m in s.metrics
        if m.name == "activity_events_save_failures"
    )
    assert points[0].attributes == {"domain": "budget_management", "event_type": "budget.created"}
