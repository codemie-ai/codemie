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

"""Hosted application open event. Log-only: no OTel instrument, so no label can carry an identity."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from codemie.configs import logger
from codemie.rest_api.security.user import User
from codemie.service.budget.attribution_resolver import AssetKind, attribution_input_for_user, select_target
from codemie.service.analytics.metric_names import MetricName
from codemie.service.monitoring.base_monitoring_service import send_log_metric
from codemie.service.monitoring.metrics_constants import MetricsAttributes


def attributed_project(user: User, app: Any) -> str | None:
    """The project an open is attributed to, by the budget attribution rule without its funded walk.

    The app's project when the viewer is a member of it and the app is not global; otherwise the viewer's default
    project (marketplace, grant, share link). `None` when the viewer has neither.
    """
    attribution = attribution_input_for_user(
        user, kind=AssetKind.PROJECT_ASSET, asset_project=app.project, is_global=app.is_global
    )
    target, _ = select_target(attribution)
    return target or user.effective_default_project()


def emit_open(user: User, app: Any, version_id: UUID, purpose: str) -> None:
    """Record that `user` opened `app`; never raises.

    `project` follows the attribution rule (`attributed_project`), so the standard Insights filters and the role-based
    scope treat the open like any other event; the app's project also goes into `hosted_app_project`. The key is
    omitted when there is no project to attribute.
    """
    try:
        viewer_project = attributed_project(user, app)
        attributes: dict[str, Any] = {
            MetricsAttributes.USER_ID: user.id,
            MetricsAttributes.USER_NAME: user.name,
            MetricsAttributes.USER_EMAIL: user.email,
            MetricsAttributes.HOSTED_APP_PROJECT: app.project,
            MetricsAttributes.HOSTED_APP_ID: str(app.id),
            MetricsAttributes.HOSTED_APP_VERSION_ID: str(version_id),
            MetricsAttributes.HOSTED_APP_PURPOSE: purpose,
            "count": 1,
        }
        if viewer_project is not None:
            attributes[MetricsAttributes.PROJECT] = viewer_project
        send_log_metric(MetricName.HOSTED_APPLICATION_OPEN_TOTAL.value, attributes)
    except Exception:
        logger.warning("Failed to emit hosted application open event", exc_info=True)
