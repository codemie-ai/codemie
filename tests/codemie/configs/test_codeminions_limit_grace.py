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

from codemie.configs import codeminions_limits as grace
from codemie.configs import component_resolution
from codemie.configs.customer_config import Component, ComponentSetting, customer_config

_ID = "features:codeminions"


def _yaml_components(value):
    settings = {"enabled": True}
    if value is not None:
        settings["limitStopGraceSeconds"] = value
    return [Component(id=_ID, settings=ComponentSetting(**settings))]


@pytest.fixture(autouse=True)
def _clean_snapshot(monkeypatch):
    component_resolution.clear_snapshot()
    yield
    component_resolution.clear_snapshot()


def _set(monkeypatch, override, yaml_value):
    component_resolution.publish_snapshot({_ID: {"limitStopGraceSeconds": override}} if override is not None else {})
    monkeypatch.setattr(customer_config, "components", _yaml_components(yaml_value))


def test_read_grace_prefers_override_then_yaml_then_default(monkeypatch):
    _set(monkeypatch, "120", 30)
    assert grace.read_limit_stop_grace_seconds() == 120

    _set(monkeypatch, None, 30)
    assert grace.read_limit_stop_grace_seconds() == 30

    _set(monkeypatch, None, None)
    assert grace.read_limit_stop_grace_seconds() == 60


@pytest.mark.parametrize("bad", ["abc", "0", "-5", "", "1.5", True])
def test_bad_override_falls_to_yaml(monkeypatch, bad):
    _set(monkeypatch, bad, 45)
    assert grace.read_limit_stop_grace_seconds() == 45


def test_bad_yaml_falls_to_default(monkeypatch):
    _set(monkeypatch, None, "soon")
    assert grace.read_limit_stop_grace_seconds() == 60


def test_policy_default_is_the_reader_default():
    assert grace.LIMIT_STOP_GRACE_SECONDS_DEFAULT == 60


def test_component_id_is_the_codeminions_feature_component():
    from codemie.configs.public_hosts import CODEMINIONS_COMPONENT_ID
    from codemie.service.codeminions.feature import FEATURE

    assert f"features:{FEATURE}" == CODEMINIONS_COMPONENT_ID


@pytest.mark.parametrize(("stored", "expected"), [("7200", 3600), ("3601", 3600), ("3600", 3600), (7200, 3600)])
def test_stored_value_above_the_upper_bound_is_clamped(monkeypatch, stored, expected):
    _set(monkeypatch, stored, None)
    assert grace.read_limit_stop_grace_seconds() == expected


def test_zero_reads_as_the_default(monkeypatch):
    _set(monkeypatch, "0", None)
    assert grace.read_limit_stop_grace_seconds() == grace.LIMIT_STOP_GRACE_SECONDS_DEFAULT


def test_shipped_yaml_carries_default_grace_of_60(monkeypatch):
    from pathlib import Path

    from codemie.configs.customer_config import CustomerConfig

    shipped = Path(__file__).resolve().parents[3] / "config/customer/customer-config.yaml"
    config = CustomerConfig(config_path=shipped)
    component = next(c for c in config.components if c.id == _ID)
    # A string: the admin UI's text input shows only string values.
    assert getattr(component.settings, "limitStopGraceSeconds") == str(grace.LIMIT_STOP_GRACE_SECONDS_DEFAULT)

    monkeypatch.setattr(customer_config, "components", config.components)
    assert grace.read_limit_stop_grace_seconds() == 60


def test_quota_settings_follow_admin_changes_and_reset(monkeypatch):
    from codemie.configs import config
    from codemie.service.codeminions.quota.policy import limits_for
    from codemie.service.customer_config_declarations import CODEMINIONS
    from codemie.service.customer_config_service import validate_and_sanitize

    monkeypatch.setattr(config, "CODEMINIONS_USER_LIVE_MAX", 7)
    settings = ComponentSetting(enabled=True, projectConcurrencyLimit="12", memberComputeLimitHours="20")
    monkeypatch.setattr(customer_config, "components", [Component(id=_ID, settings=settings)])
    payload = {
        **CODEMINIONS.empty_value(),
        "projectConcurrencyLimit": "15",
        "memberConcurrencyLimit": "4",
        "userLiveMax": "5",
        "projectComputeLimitHours": "600",
        "memberComputeLimitHours": "90",
        "computeWarningPercent": "65",
    }
    component_resolution.publish_snapshot({_ID: validate_and_sanitize(CODEMINIONS, payload)})
    limits = limits_for("demo")
    assert (limits.project_concurrency, limits.member_concurrency, limits.user_live_max) == (15, 4, 5)
    assert (limits.project_compute_seconds, limits.member_compute_seconds) == (600 * 3600, 90 * 3600)
    assert limits.warning_ratio == 0.65
    component_resolution.publish_snapshot({_ID: {"enabled": True, "computeWarningPercent": "100"}})
    restored = limits_for("demo")
    assert (restored.project_concurrency, restored.member_compute_seconds) == (12, 20 * 3600)
    assert (restored.user_live_max, restored.warning_ratio) == (7, 0.8)
