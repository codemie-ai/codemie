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

"""Start-up checks of the workflow recovery settings. Names failed settings, never their values."""

from __future__ import annotations

from codemie.configs.config import Config

# Settings that count seconds or items: each must be a whole number above zero.
_COUNT_SETTINGS = (
    "PLATFORM_HEARTBEAT_INTERVAL_SECONDS",
    "PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS",
    "PLATFORM_HEARTBEAT_RETENTION_SECONDS",
    "WORKFLOW_RECOVERY_DETECTOR_INTERVAL_SECONDS",
    "WORKFLOW_RECOVERY_LAUNCHER_INTERVAL_SECONDS",
    "WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS",
    "WORKFLOW_RECOVERY_LEASE_STALE_AFTER_SECONDS",
    "WORKFLOW_RECOVERY_PROGRESS_WRITE_INTERVAL_SECONDS",
    "WORKFLOW_RECOVERY_MAX_LAUNCHES_PER_PASS",
    "WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD",
    "WORKFLOW_RECOVERY_INLINE_MAX_WAIT_SECONDS",
    "WORKFLOW_RECOVERY_DEFAULT_MAX_ATTEMPTS",
    "WORKFLOW_RECOVERY_LEADER_LOCK_TTL_SECONDS",
    "WORKFLOW_RECOVERY_LEADER_LOCK_RENEW_INTERVAL_SECONDS",
    "WORKFLOW_RECOVERY_DRAIN_WINDOW_SECONDS",
    "WORKFLOW_RECOVERY_RETENTION_SECONDS",
    "WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS",
)

# (larger setting, smaller setting, factor): larger >= factor * smaller, or strictly greater when factor is None.
_RELATIONS = (
    ("PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS", "PLATFORM_HEARTBEAT_INTERVAL_SECONDS", 3),
    ("WORKFLOW_RECOVERY_LEASE_STALE_AFTER_SECONDS", "WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS", 3),
    ("WORKFLOW_RECOVERY_LEADER_LOCK_TTL_SECONDS", "WORKFLOW_RECOVERY_LEADER_LOCK_RENEW_INTERVAL_SECONDS", None),
    ("PLATFORM_HEARTBEAT_RETENTION_SECONDS", "PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS", None),
)


def _is_positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def validate_settings(cfg: Config) -> list[str]:
    """Return the names of failed settings; an empty list means the settings are valid."""
    failed = [name for name in _COUNT_SETTINGS if not _is_positive_int(getattr(cfg, name))]
    for larger, smaller, factor in _RELATIONS:
        if larger in failed or smaller in failed:
            continue
        big, small = getattr(cfg, larger), getattr(cfg, smaller)
        ok = big >= factor * small if factor else big > small
        if not ok:
            failed.append(larger)
    return failed
