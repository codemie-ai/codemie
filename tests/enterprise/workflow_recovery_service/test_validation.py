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

import pytest

from codemie.configs.config import Config
from codemie.enterprise.workflow_recovery_service.validation import validate_settings


def _cfg(**kw) -> Config:
    return Config(_env_file=None, **kw)


def test_defaults_are_valid() -> None:
    assert validate_settings(_cfg()) == []


@pytest.mark.parametrize(
    "kw,name",
    [
        (
            {"PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS": 29, "PLATFORM_HEARTBEAT_INTERVAL_SECONDS": 10},
            "PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS",
        ),
        (
            {"WORKFLOW_RECOVERY_LEASE_STALE_AFTER_SECONDS": 29, "WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS": 10},
            "WORKFLOW_RECOVERY_LEASE_STALE_AFTER_SECONDS",
        ),
        (
            {
                "WORKFLOW_RECOVERY_LEADER_LOCK_TTL_SECONDS": 10,
                "WORKFLOW_RECOVERY_LEADER_LOCK_RENEW_INTERVAL_SECONDS": 10,
            },
            "WORKFLOW_RECOVERY_LEADER_LOCK_TTL_SECONDS",
        ),
        (
            {"PLATFORM_HEARTBEAT_RETENTION_SECONDS": 60, "PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS": 60},
            "PLATFORM_HEARTBEAT_RETENTION_SECONDS",
        ),
    ],
)
def test_failed_relation_names_setting(kw, name) -> None:
    assert name in validate_settings(_cfg(**kw))


def test_exact_boundaries_pass() -> None:
    cfg = _cfg(
        PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS=30,
        PLATFORM_HEARTBEAT_INTERVAL_SECONDS=10,
        PLATFORM_HEARTBEAT_RETENTION_SECONDS=61,
    )
    assert validate_settings(cfg) == []


@pytest.mark.parametrize("value", [0, -5, "abc"])
@pytest.mark.parametrize(
    "name",
    [
        "WORKFLOW_RECOVERY_MAX_LAUNCHES_PER_PASS",
        "WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD",
        "WORKFLOW_RECOVERY_DRAIN_WINDOW_SECONDS",
    ],
)
def test_bad_number_names_setting(name, value) -> None:
    assert name in validate_settings(_cfg(**{name: value}))


def test_bad_number_in_relation_is_reported_once_without_crash() -> None:
    result = validate_settings(_cfg(PLATFORM_HEARTBEAT_INTERVAL_SECONDS="abc"))
    assert result == ["PLATFORM_HEARTBEAT_INTERVAL_SECONDS"]
