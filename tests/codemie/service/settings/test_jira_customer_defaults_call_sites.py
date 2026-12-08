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

"""The Jira customer defaults (url, cloud) reach every site that builds a JiraConfig through ``build_config``.

The defaults are no longer JiraConfig field defaults, so a site that reverts to ``JiraConfig(**values)`` would build
``url=''`` and ``cloud=False`` (Bearer instead of Basic) on a deployment that sets them.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.configs.customer_config import customer_config
from codemie.core.models import ToolConfig
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service.settings import settings_tester
from codemie.service.settings.settings import SettingsService
from codemie.service.settings.settings_tester import SettingsTester
from codemie.service.tools.discovery.tool_discovery_service import ToolDiscoveryService
from codemie_tools.base.models import CredentialTypes
from codemie_tools.core.project_management.jira.models import JiraConfig

CUSTOMER_URL = "https://jira.customer.example/"


@pytest.fixture(autouse=True)
def customer_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(customer_config, "tool_defaults", {"jira": {"url": CUSTOMER_URL, "cloud": True}})


def _assert_customer_defaults(config: JiraConfig) -> None:
    assert isinstance(config, JiraConfig)
    assert config.url == CUSTOMER_URL
    assert config.cloud is True


def test_settings_service_tool_creds_get_the_customer_defaults() -> None:
    tool_config = ToolConfig(name="jira", tool_creds={"token": "t", "username": "u@example.com"})

    _assert_customer_defaults(SettingsService.get_config(JiraConfig, user_id="u1", tool_config=tool_config))


def test_settings_service_stored_setting_gets_the_customer_defaults() -> None:
    setting = Settings(
        id="s1",
        user_id="u1",
        project_name="p1",
        setting_type=SettingType.USER,
        credential_type=CredentialTypes.JIRA,
        credential_values=[CredentialValues(key="token", value="t")],
    )

    with patch.object(SettingsService, "_lookup_setting", return_value=setting):
        config = SettingsService.get_config(JiraConfig, user_id="u1", project_name="p1")

    _assert_customer_defaults(config)
    assert config.token == "t"


def test_settings_tester_jira_check_gets_the_customer_defaults() -> None:
    tester = object.__new__(SettingsTester)
    tester.credential_values = {"token": "t", "username": "u@example.com"}
    built = []

    def tool(*, config):
        built.append(config)
        return MagicMock(healthcheck=MagicMock(return_value=(True, "ok")))

    with patch.object(settings_tester, "GenericJiraIssueTool", side_effect=tool):
        assert tester._test_jira() == (True, "ok")

    [config] = built
    _assert_customer_defaults(config)


def test_tool_discovery_toolkit_gets_the_customer_defaults() -> None:
    toolkit_class = MagicMock()
    tool_info = SimpleNamespace(toolkit_class=toolkit_class, config_class=JiraConfig, config_param_name="config")

    ToolDiscoveryService.create_toolkit_instance(tool_info, {"token": "t"})

    _assert_customer_defaults(toolkit_class.call_args.kwargs["config"])
