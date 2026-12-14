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

"""The E4 ``egress`` object of ``session.start``, built from the egress settings."""

from __future__ import annotations

import pytest

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.configs import config
from codemie.service.codeminions.channel.errors import InvalidRequest
from codemie.service.codeminions.sessions.egress import (
    EgressNotConfigured,
    EgressRule,
    egress_from_config,
    egress_policy,
    egress_policy_from_config,
    start_egress,
)
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.service.codeminions.conftest import GATEWAY_BASE, LLM_BASE


def test_egress_is_contract_valid_with_only_the_gateway_and_llm_hosts():
    egress = egress_from_config()

    assert egress == {
        "gateway_base": GATEWAY_BASE,
        "llm": {"base": LLM_BASE, "key": "placeholder"},
        "clis": [{"name": "gh", "token": "placeholder"}, {"name": "glab", "token": "placeholder"}],
        "interceptor": {"gateway_host": "gateway.example.invalid", "llm_host": "llm.example.invalid"},
    }
    contract_module.load(contract_module.current()).validate_settings(egress)
    FakeRouter().client().check_message("m-1", "session.start", {"egress": egress}, version=contract_module.current())


def test_egress_drops_git_mirrors_and_cli_base_from_the_shape():
    egress = egress_from_config()

    assert "git" not in egress
    assert "mirrors" not in egress
    assert egress["clis"]
    assert all("base" not in cli for cli in egress["clis"])


def test_egress_clis_are_gh_then_glab_with_the_placeholder_token():
    egress = egress_from_config()

    assert [cli["name"] for cli in egress["clis"]] == ["gh", "glab"]
    assert {cli["token"] for cli in egress["clis"]} == {"placeholder"}
    contract_module.load(contract_module.current()).validate_settings(egress)


def _check_start(payload: dict) -> None:
    FakeRouter().client().check_message("m-1", "session.start", payload, version=contract_module.current())


def test_session_start_with_repositories_and_setup_is_contract_valid():
    _check_start(
        {
            "egress": egress_from_config(),
            "repositories": [{"name": "a", "url": "u"}, {"name": "b", "url": "u", "branch": "main"}],
            "setup": "make deps",
        }
    )


def test_session_start_without_egress_breaks_the_contract():
    with pytest.raises(InvalidRequest):
        _check_start({"repositories": [{"name": "a", "url": "u"}], "setup": "x"})


@pytest.mark.parametrize("entry", [{"name": "", "url": "u"}, {"name": "a", "url": "u", "branch": ""}])
def test_session_start_empty_name_or_branch_breaks_the_contract(entry):
    with pytest.raises(InvalidRequest):
        _check_start({"egress": egress_from_config(), "repositories": [entry]})


@pytest.mark.parametrize(
    ("gateway", "llm", "missing"),
    [
        ("", LLM_BASE, ["CODEMINIONS_GATEWAY_BASE_URL"]),
        (GATEWAY_BASE, "  ", ["CODEMINIONS_LLM_BASE_URL"]),
        ("", "", ["CODEMINIONS_GATEWAY_BASE_URL", "CODEMINIONS_LLM_BASE_URL"]),
    ],
)
def test_unset_settings_are_named(gateway, llm, missing):
    with pytest.raises(EgressNotConfigured) as error:
        start_egress(gateway, llm)

    assert error.value.settings == missing


def test_egress_from_config_reads_the_settings(monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_LLM_BASE_URL", "")

    with pytest.raises(EgressNotConfigured):
        egress_from_config()


# --- egress policy (AC8) ---------------------------------------------------------------------------------------------


def _set_urls(monkeypatch, gateway, llm):
    monkeypatch.setattr(config, "CODEMINIONS_GATEWAY_BASE_URL", gateway)
    monkeypatch.setattr(config, "CODEMINIONS_LLM_BASE_URL", llm)


def test_policy_has_the_two_rules_with_audiences_and_defaults():
    policy = egress_policy_from_config()

    assert policy.expiration_seconds == 900
    assert policy.rules == (
        EgressRule("gateway.example.invalid", 443, "https", "codemie-integrations"),
        EgressRule("llm.example.invalid", 443, "https", "codemie-llm"),
    )
    assert all(rule.header == "Authorization" and rule.prefix == "Bearer " for rule in policy.rules)


def test_policy_takes_scheme_and_port_from_the_urls(monkeypatch):
    _set_urls(monkeypatch, "http://gateway.internal:8080/api", "https://llm.internal:8443")
    monkeypatch.setattr(config, "CODEMINIONS_ALLOW_HTTP_EGRESS", True)

    policy = egress_policy_from_config()

    assert policy.rules[0] == EgressRule("gateway.internal", 8080, "http", "codemie-integrations")
    assert policy.rules[1] == EgressRule("llm.internal", 8443, "https", "codemie-llm")


def test_http_url_without_a_port_defaults_to_80(monkeypatch):
    _set_urls(monkeypatch, "http://gateway.internal", LLM_BASE)
    monkeypatch.setattr(config, "CODEMINIONS_ALLOW_HTTP_EGRESS", True)

    assert egress_policy_from_config().rules[0].port == 80


@pytest.mark.parametrize(
    ("gateway", "llm", "named"),
    [
        ("http://gateway.example.invalid", LLM_BASE, "CODEMINIONS_GATEWAY_BASE_URL"),
        (GATEWAY_BASE, "http://llm.example.invalid", "CODEMINIONS_LLM_BASE_URL"),
    ],
)
def test_http_rule_refused_without_allow(gateway, llm, named):
    with pytest.raises(EgressNotConfigured) as error:
        egress_policy(gateway, llm)

    assert error.value.settings == [named]
    assert "http" in str(error.value)
    assert config.CODEMINIONS_ALLOW_HTTP_EGRESS is False


def test_http_rule_accepted_with_allow():
    policy = egress_policy("http://gateway.internal:8080", "http://llm.internal", allow_http=True)

    assert [rule.scheme for rule in policy.rules] == ["http", "http"]


@pytest.mark.parametrize(
    ("gateway", "llm", "named"),
    [
        ("", LLM_BASE, "CODEMINIONS_GATEWAY_BASE_URL"),
        (GATEWAY_BASE, " ", "CODEMINIONS_LLM_BASE_URL"),
        ("https://10.0.0.5", LLM_BASE, "CODEMINIONS_GATEWAY_BASE_URL"),
        (GATEWAY_BASE, "https://[::1]:8443", "CODEMINIONS_LLM_BASE_URL"),
        ("https://Gateway.example.invalid", LLM_BASE, "CODEMINIONS_GATEWAY_BASE_URL"),
        (GATEWAY_BASE, "https://llm_host.example.invalid", "CODEMINIONS_LLM_BASE_URL"),
        (GATEWAY_BASE, "https://-llm.example.invalid", "CODEMINIONS_LLM_BASE_URL"),
        (GATEWAY_BASE, "ftp://llm.example.invalid", "CODEMINIONS_LLM_BASE_URL"),
        (GATEWAY_BASE, "llm.example.invalid", "CODEMINIONS_LLM_BASE_URL"),
        ("https://user:secret@gateway.example.invalid", LLM_BASE, "CODEMINIONS_GATEWAY_BASE_URL"),
        (GATEWAY_BASE, "https://llm.example.invalid:notaport", "CODEMINIONS_LLM_BASE_URL"),
    ],
)
def test_invalid_urls_are_refused_naming_only_the_setting(monkeypatch, gateway, llm, named):
    _set_urls(monkeypatch, gateway, llm)

    with pytest.raises(EgressNotConfigured) as error:
        egress_policy_from_config()

    assert error.value.settings == [named]
    assert "secret" not in str(error.value)


def test_the_same_host_and_port_on_both_rules_is_refused(monkeypatch):
    _set_urls(monkeypatch, "https://shared.example.invalid/gw", "https://shared.example.invalid/llm")

    with pytest.raises(EgressNotConfigured) as error:
        egress_policy_from_config()

    assert error.value.settings == ["CODEMINIONS_GATEWAY_BASE_URL", "CODEMINIONS_LLM_BASE_URL"]


def test_the_same_host_on_different_ports_is_allowed(monkeypatch):
    _set_urls(monkeypatch, "https://shared.example.invalid:8443", "https://shared.example.invalid")

    assert [rule.port for rule in egress_policy_from_config().rules] == [8443, 443]


@pytest.mark.parametrize("url", ["https://gw.example.com:0", "http://gw.example.com:0/v1"])
def test_a_base_url_with_port_zero_is_invalid(url):
    """CR-012: port 0 is refused at admission (503), not at the substrate's policy step."""
    with pytest.raises(EgressNotConfigured) as raised:
        egress_policy(url, LLM_BASE)

    assert raised.value.settings == ["CODEMINIONS_GATEWAY_BASE_URL"]
