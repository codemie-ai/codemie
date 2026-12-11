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

from __future__ import annotations

import dataclasses
import os
import re

import pytest

from codemie.configs.config import Config
from codemie.service.codeminions.sandbox.substrate.settings import (
    SENTINEL_ATESPACE,
    SubstrateEnv,
    SubstrateSettings,
    static_verdict,
)
from codemie.service.codeminions.sandbox.substrate.transport import RouterSettings

ENDPOINT = "substrate.internal.example:7443"
ATESPACE = "team-atespace-7"
TLS_NAME = "substrate.tls.example"
ROUTER = "https://router.internal.example"


def _config(tmp_path, **overrides):
    ca = tmp_path / "ca.pem"
    ca.write_text("ca")
    bundle = tmp_path / "bundle.pem"
    bundle.write_text("bundle")
    values = {
        "CODEMINIONS_SUBSTRATE_ENDPOINT": ENDPOINT,
        "CODEMINIONS_SUBSTRATE_ATESPACE": ATESPACE,
        "CODEMINIONS_SUBSTRATE_TEMPLATE": "tmpl-secret-name",
        "CODEMINIONS_SUBSTRATE_CA_PATH": str(ca),
        "CODEMINIONS_SUBSTRATE_BUNDLE_PATH": str(bundle),
        "CODEMINIONS_SUBSTRATE_TLS_SERVER_NAME": TLS_NAME,
        "CODEMINIONS_SUBSTRATE_VERSION": "v1.0.3",
        "CODEMINIONS_SUBSTRATE_READ_DEADLINE_S": 10,
        "CODEMINIONS_SUBSTRATE_MUTATION_DEADLINE_S": 30,
        "CODEMINIONS_SUBSTRATE_PROBE_DEADLINE_S": 3,
        "CODEMINIONS_SUBSTRATE_REPROBE_INTERVAL_S": 30,
        "CODEMINIONS_ROUTER_BASE_URL": ROUTER,
    }
    values.update(overrides)
    return SubstrateEnv.model_construct(**values)


def _settings(tmp_path, **overrides):
    return SubstrateSettings.from_env(_config(tmp_path, **overrides))


def test_valid_settings_have_no_verdict(tmp_path):
    assert static_verdict(_settings(tmp_path)) is None


def test_from_env_carries_every_setting(tmp_path):
    s = _settings(tmp_path)
    assert (s.endpoint, s.atespace, s.template, s.tls_server_name) == (ENDPOINT, ATESPACE, "tmpl-secret-name", TLS_NAME)
    assert (s.version, s.router_base_url) == ("v1.0.3", ROUTER)
    assert (s.read_deadline_s, s.mutation_deadline_s, s.probe_deadline_s, s.reprobe_interval_s) == (10, 30, 3, 30)


def test_settings_are_frozen(tmp_path):
    with pytest.raises(dataclasses.FrozenInstanceError):
        _settings(tmp_path).endpoint = "x"


def test_from_env_tolerates_missing_and_odd_values():
    s = SubstrateSettings.from_env(
        SubstrateEnv.model_construct(CODEMINIONS_SUBSTRATE_ENDPOINT=None, CODEMINIONS_SUBSTRATE_READ_DEADLINE_S="abc")
    )
    assert s.endpoint == ""
    assert s.read_deadline_s == 10
    assert static_verdict(s) == "CODEMINIONS_SUBSTRATE_ENDPOINT is not set"


def test_sentinel_is_a_dns_label():
    assert re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", SENTINEL_ATESPACE)
    assert len(SENTINEL_ATESPACE) <= 63


@pytest.mark.parametrize(
    ("overrides", "setting"),
    [
        ({"CODEMINIONS_SUBSTRATE_ENDPOINT": ""}, "CODEMINIONS_SUBSTRATE_ENDPOINT"),
        ({"CODEMINIONS_SUBSTRATE_ENDPOINT": "   "}, "CODEMINIONS_SUBSTRATE_ENDPOINT"),
        ({"CODEMINIONS_SUBSTRATE_VERSION": ""}, "CODEMINIONS_SUBSTRATE_VERSION"),
        ({"CODEMINIONS_SUBSTRATE_VERSION": "v1.1.0"}, "CODEMINIONS_SUBSTRATE_VERSION"),
        ({"CODEMINIONS_SUBSTRATE_VERSION": "v2.0.1"}, "CODEMINIONS_SUBSTRATE_VERSION"),
        ({"CODEMINIONS_SUBSTRATE_VERSION": "v1.0."}, "CODEMINIONS_SUBSTRATE_VERSION"),
        ({"CODEMINIONS_SUBSTRATE_VERSION": "v1.0.x"}, "CODEMINIONS_SUBSTRATE_VERSION"),
        ({"CODEMINIONS_SUBSTRATE_VERSION": "v1.0.3-rc1"}, "CODEMINIONS_SUBSTRATE_VERSION"),
        ({"CODEMINIONS_SUBSTRATE_ATESPACE": ""}, "CODEMINIONS_SUBSTRATE_ATESPACE"),
        ({"CODEMINIONS_SUBSTRATE_ATESPACE": SENTINEL_ATESPACE}, "CODEMINIONS_SUBSTRATE_ATESPACE"),
    ],
)
def test_static_verdict_names_the_setting(tmp_path, overrides, setting):
    reason = static_verdict(_settings(tmp_path, **overrides))
    assert reason is not None
    assert setting in reason


@pytest.mark.parametrize(
    ("setting", "kind"),
    [
        ("CODEMINIONS_SUBSTRATE_CA_PATH", "missing"),
        ("CODEMINIONS_SUBSTRATE_CA_PATH", "unset"),
        ("CODEMINIONS_SUBSTRATE_CA_PATH", "directory"),
        ("CODEMINIONS_SUBSTRATE_CA_PATH", "chmod"),
        ("CODEMINIONS_SUBSTRATE_BUNDLE_PATH", "missing"),
        ("CODEMINIONS_SUBSTRATE_BUNDLE_PATH", "unset"),
        ("CODEMINIONS_SUBSTRATE_BUNDLE_PATH", "directory"),
        ("CODEMINIONS_SUBSTRATE_BUNDLE_PATH", "chmod"),
    ],
)
def test_static_verdict_unusable_file(tmp_path, setting, kind):
    path = tmp_path / "f.pem"
    if kind == "directory":
        path.mkdir()
    elif kind == "chmod":
        if os.geteuid() == 0:
            pytest.skip("root can read any file")
        path.write_text("x")
        path.chmod(0)
    value = "" if kind == "unset" else str(path)
    try:
        reason = static_verdict(_settings(tmp_path, **{setting: value}))
    finally:
        if kind == "chmod":
            path.chmod(0o600)
    assert reason is not None
    assert setting in reason
    assert str(path) not in reason


def test_check_order_endpoint_before_version_before_atespace_before_files(tmp_path):
    bad = {
        "CODEMINIONS_SUBSTRATE_ENDPOINT": "",
        "CODEMINIONS_SUBSTRATE_VERSION": "nope",
        "CODEMINIONS_SUBSTRATE_ATESPACE": "",
        "CODEMINIONS_SUBSTRATE_CA_PATH": "/missing/ca",
        "CODEMINIONS_SUBSTRATE_BUNDLE_PATH": "/missing/bundle",
    }
    for setting in bad:
        reason = static_verdict(_settings(tmp_path, **bad))
        assert setting in reason
        bad = {k: v for k, v in bad.items() if k != setting}


def test_reasons_never_contain_setting_values(tmp_path):
    secret_endpoint_cases = [
        {"CODEMINIONS_SUBSTRATE_VERSION": "v9.9.9-secret"},
        {"CODEMINIONS_SUBSTRATE_ATESPACE": SENTINEL_ATESPACE},
        {"CODEMINIONS_SUBSTRATE_CA_PATH": "/nonexistent/ca-secret.pem"},
        {"CODEMINIONS_SUBSTRATE_BUNDLE_PATH": "/nonexistent/bundle-secret.pem"},
    ]
    for overrides in secret_endpoint_cases:
        reason = static_verdict(_settings(tmp_path, **overrides))
        assert reason is not None
        for value in (*overrides.values(), ENDPOINT, TLS_NAME, ROUTER, ATESPACE, "tmpl-secret-name"):
            assert value not in reason


def test_reads_env_absent_from_config(monkeypatch):
    monkeypatch.setenv("CODEMINIONS_SUBSTRATE_ATESPACE", "x")
    monkeypatch.setenv("CODEMINIONS_ROUTER_POOL_SIZE", "42")

    assert "CODEMINIONS_SUBSTRATE_ATESPACE" not in Config.model_fields
    assert "CODEMINIONS_ROUTER_POOL_SIZE" not in Config.model_fields
    assert SubstrateSettings.load().atespace == "x"
    assert RouterSettings.load().pool_size == 42
