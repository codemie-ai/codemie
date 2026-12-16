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

"""Workflow recovery settings (WORKFLOW_RECOVERY_*, PLATFORM_HEARTBEAT_*)."""

from __future__ import annotations

import os

import pytest

from codemie.configs.config import Config


@pytest.fixture
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("WORKFLOW_RECOVERY_", "PLATFORM_HEARTBEAT_", "WORKFLOW_MAX_CONCURRENT")):
            monkeypatch.delenv(name)


def test_workflow_recovery_defaults_and_bad_number_loads(clean_env, monkeypatch) -> None:
    cfg = Config(_env_file=None)
    assert cfg.PLATFORM_HEARTBEAT_INTERVAL_SECONDS == 10
    assert cfg.PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS == 60
    assert cfg.WORKFLOW_RECOVERY_JITTER == 0.25
    assert cfg.WORKFLOW_RECOVERY_MISSING_RECORD_ACTION == "needs_triage"
    assert cfg.WORKFLOW_RECOVERY_REDIS_URL is None

    monkeypatch.setenv("PLATFORM_HEARTBEAT_INTERVAL_SECONDS", "20")
    monkeypatch.setenv("WORKFLOW_RECOVERY_JITTER", "0.5")
    monkeypatch.setenv("WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS", "abc")
    cfg = Config(_env_file=None)
    assert cfg.PLATFORM_HEARTBEAT_INTERVAL_SECONDS == 20
    assert cfg.WORKFLOW_RECOVERY_JITTER == 0.5
    assert cfg.WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS == "abc"


def test_to_safe_dict_drops_recovery_redis_url(clean_env) -> None:
    cfg = Config(_env_file=None, WORKFLOW_RECOVERY_REDIS_URL="redis://:s3cr3tpw@host:6379/0")
    safe = cfg.to_safe_dict()
    assert "WORKFLOW_RECOVERY_REDIS_URL" not in safe
    assert "s3cr3tpw" not in str(safe)
