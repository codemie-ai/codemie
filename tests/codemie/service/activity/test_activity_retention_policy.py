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

from unittest.mock import patch

from codemie.service.activity.activity_retention_policy import (
    resolve_domain_cutoff_days,
    resolve_event_type_cutoff_days,
)


def test_mapped_domain_returns_its_override():
    with patch("codemie.configs.config.config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {"budget_management": 2555}):
        assert resolve_domain_cutoff_days("budget_management") == 2555


def test_unmapped_domain_falls_back_to_the_scalar_default():
    with (
        patch("codemie.configs.config.config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", {}),
        patch("codemie.configs.config.config.ACTIVITY_EVENTS_RETENTION_DAYS", 90),
    ):
        assert resolve_domain_cutoff_days("marketplace") == 90


def test_unmapped_event_type_falls_back_to_the_scalar_default():
    with (
        patch("codemie.configs.config.config.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", {}),
        patch("codemie.configs.config.config.ACTIVITY_EVENTS_RETENTION_DAYS", 90),
    ):
        assert resolve_event_type_cutoff_days("user.created") == 90
