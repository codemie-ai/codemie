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

"""Hosted application open event: log-only metric, viewer project attribution (EPMCDME-17242)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from codemie.rest_api.security.user import User
from codemie.service.analytics.metric_names import MetricName
from codemie.service.analytics.query_builder import SecureQueryBuilder
from codemie.service.hosted_applications import usage_events
from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService

LOG_TARGET = "codemie.service.monitoring.base_monitoring_service.logger"


def _user() -> User:
    return User(id="u-1", name="Ann", email="ann@example.com")


def _app(project="P1", is_global=False):
    return SimpleNamespace(id=uuid4(), project=project, is_global=is_global)


def _emit(viewer_project, app=None, user=None):
    app = app or _app()
    version_id = uuid4()
    with (
        patch(LOG_TARGET) as log,
        patch.object(User, "effective_default_project", return_value=viewer_project),
    ):
        usage_events.emit_open(user or _user(), app, version_id, "open")
    payload = json.loads(log.info.call_args.args[0])
    return payload, app, version_id


def test_log_line_carries_attributes():
    payload, app, version_id = _emit("P2")

    assert payload["metric_name"] == "hosted_application_open_total"
    attrs = payload["attributes"]
    assert attrs["user_id"] == "u-1"
    assert attrs["user_name"] == "Ann"
    assert attrs["user_email"] == "ann@example.com"
    assert attrs["hosted_app_id"] == str(app.id)
    assert attrs["hosted_app_version_id"] == str(version_id)
    assert attrs["hosted_app_purpose"] == "open"
    assert attrs["count"] == 1


def test_project_is_viewer_default_never_app_project():
    payload, _, _ = _emit("P2", app=_app("P1"))

    attrs = payload["attributes"]
    assert attrs["project"] == "P2"
    assert attrs["hosted_app_project"] == "P1"


def _member(*projects: str) -> User:
    return User(id="u-1", name="Ann", email="ann@example.com", project_names=list(projects))


def test_member_of_the_app_project_is_attributed_to_it():
    payload, _, _ = _emit("P2", app=_app("P1"), user=_member("P1", "P2"))

    attrs = payload["attributes"]
    assert attrs["project"] == "P1"
    assert attrs["hosted_app_project"] == "P1"


def test_non_member_is_attributed_to_the_default_project():
    payload, _, _ = _emit("P2", app=_app("P1"), user=_member("P2"))

    assert payload["attributes"]["project"] == "P2"
    assert payload["attributes"]["hosted_app_project"] == "P1"


def test_global_app_is_attributed_to_the_default_project():
    payload, _, _ = _emit("P2", app=_app("P1", is_global=True), user=_member("P1", "P2"))

    assert payload["attributes"]["project"] == "P2"


def test_no_default_and_not_member_omits_project():
    payload, _, _ = _emit(None, app=_app("P1"), user=_member())

    assert "project" not in payload["attributes"]


def test_project_key_absent_without_viewer_project():
    payload, _, _ = _emit(None, app=_app("P1"))

    assert "project" not in payload["attributes"]
    assert payload["attributes"]["hosted_app_project"] == "P1"


def test_no_otel_instrument_is_created():
    before = dict(BaseMonitoringService._counters)
    with patch.object(BaseMonitoringService, "send_count_metric") as count:
        _emit("P2")
    assert count.call_count == 0
    assert BaseMonitoringService._counters == before


def test_never_raises():
    with patch.object(usage_events, "send_log_metric", side_effect=RuntimeError("boom")):
        usage_events.emit_open(_user(), _app(), uuid4(), "open")


def _matches(query: dict, doc: dict) -> bool:
    """Tiny evaluator for the bool/term/terms subset the access filter emits."""
    if "term" in query:
        ((field, value),) = query["term"].items()
        return doc.get(field) == value
    if "terms" in query:
        ((field, values),) = query["terms"].items()
        return doc.get(field) in values
    bool_q = query["bool"]
    if not all(_matches(q, doc) for q in bool_q.get("must", []) + bool_q.get("filter", [])):
        return False
    should = bool_q.get("should", [])
    return not should or any(_matches(q, doc) for q in should)


def _admin_of(project: str) -> Mock:
    user = Mock(id=f"admin-of-{project}", project_names=[], admin_project_names=[project])
    user.is_admin = False
    user.is_auditor = False
    return user


def test_event_counts_for_viewer_project_admin_not_app_project_admin():
    """D14/AC11a: summary, DAU/MAU, users and projects queries all go through SecureQueryBuilder."""
    payload, _, _ = _emit("P2", app=_app("P1"))
    doc = {f"attributes.{k}.keyword": v for k, v in payload["attributes"].items()}
    doc["metric_name.keyword"] = payload["metric_name"]

    assert not _matches(SecureQueryBuilder(_admin_of("P1")).build(), doc)
    assert _matches(SecureQueryBuilder(_admin_of("P2")).build(), doc)


def test_member_open_counts_for_the_app_project_admin():
    """AC11a: a member's open is attributed to the app's project, so that project's admin sees it, a stranger's admin does not."""
    payload, _, _ = _emit("P2", app=_app("P1"), user=_member("P1", "P2"))
    doc = {f"attributes.{k}.keyword": v for k, v in payload["attributes"].items()}
    doc["metric_name.keyword"] = payload["metric_name"]

    assert _matches(SecureQueryBuilder(_admin_of("P1")).build(), doc)
    assert not _matches(SecureQueryBuilder(_admin_of("P2")).build(), doc)


def test_metric_is_activity_only():
    name = MetricName.HOSTED_APPLICATION_OPEN_TOTAL
    assert name in MetricName.ACTIVITY_METRICS
    assert name not in MetricName.SPENDING_METRICS
    assert name not in MetricName.PLATFORM_METRICS
