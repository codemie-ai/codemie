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

"""Validation messages of the Integration Settings test path.

Empty required fields are caught by ``CodeMieTool._validate_config`` (run by ``healthcheck``); values that fail to
build the config raise a pydantic ``ValidationError`` that the router humanizes.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ValidationError, model_validator

from codemie.configs.customer_config import customer_config
from codemie.service.settings.config_builder import build_config
from codemie.service.settings.settings_tester import SettingsTester
from codemie_tools.base.utils import humanize_error
from codemie_integrations.config.jira import JiraConfig
from codemie_tools.cloud.aws.models import AWSConfig
from codemie_tools.cloud.azure.models import AzureConfig
from codemie_tools.cloud.gcp.models import GCPConfig
from codemie_tools.cloud.kubernetes.models import KubernetesConfig
from codemie_tools.code.models import SonarConfig
from codemie_tools.core.project_management.confluence.models import ConfluenceConfig
from codemie_tools.core.project_management.xwiki.models import XWikiConfig
from codemie_tools.data_management.sql.models import SQLConfig
from codemie_tools.itsm.servicenow.models import ServiceNowConfig
from codemie_tools.notification.email.models import EmailToolConfig
from codemie_tools.qa.xray.models import XrayConfig
from codemie_tools.qa.zephyr.models import ZephyrConfig
from codemie_tools.report_portal.models import ReportPortalConfig
from codemie_tools.sharepoint.models import SharePointConfig

FORBIDDEN_TEXT = ("input_value", "type=", "input_type", "errors.pydantic.dev", "AttributeError", "NoneType")
SECRET = "sek-TEST-7781"
CUSTOMER_URL = "https://jira.customer.example/"

CONFIG_CLASSES = [
    XWikiConfig,
    ServiceNowConfig,
    SharePointConfig,
    JiraConfig,
    ConfluenceConfig,
    KubernetesConfig,
    AWSConfig,
    GCPConfig,
    AzureConfig,
    EmailToolConfig,
    ZephyrConfig,
    XrayConfig,
    SonarConfig,
    ReportPortalConfig,
    SQLConfig,
]


def _assert_clean(message: str) -> None:
    for text in FORBIDDEN_TEXT:
        assert text not in message
    assert SECRET not in message


def _validation_error(config_cls: type[BaseModel], values: dict[str, Any]) -> ValidationError:
    with pytest.raises(ValidationError) as exc:
        build_config(config_cls, values)
    return exc.value


def test_invalid_value_named_by_field() -> None:
    # verify_ssl is Optional[bool]; the int 2 is not a boolean
    values = {"base_url": "https://xray.example", "client_id": "id", "client_secret": "s", "verify_ssl": 2}

    message = humanize_error(_validation_error(XrayConfig, values))

    assert message.startswith("Verify_ssl:")
    _assert_clean(message)


def test_model_level_error_has_no_leading_colon() -> None:
    class RejectingConfig(BaseModel):
        name: str = ""

        @model_validator(mode="before")
        @classmethod
        def reject(cls, values: Any) -> Any:
            raise ValueError("model level problem")

    message = humanize_error(_validation_error(RejectingConfig, {}))

    assert message == "Value error, model level problem"


def test_sql_missing_fields_error_has_no_leading_colon() -> None:
    values = {"dialect": "postgres", "username": "u", "password": "p", "database_name": "d"}

    message = humanize_error(_validation_error(SQLConfig, values))

    assert message
    assert not message.startswith(":")
    assert ": value error," not in message[:15]
    _assert_clean(message)


def test_marked_fields_have_titles() -> None:
    for config_cls in CONFIG_CLASSES:
        for field_name, field_info in config_cls.model_fields.items():
            if (field_info.json_schema_extra or {}).get("required_at_runtime"):
                assert field_info.title, f"{config_cls.__name__}.{field_name}"


def test_jira_customer_default_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(customer_config, "tool_defaults", {"jira": {"url": CUSTOMER_URL, "cloud": True}})

    config = build_config(JiraConfig, {"token": "t", "username": "u@example.com"})

    assert config.url == CUSTOMER_URL
    assert config.cloud is True


def test_sharepoint_oauth_without_token_is_not_signed_in() -> None:
    tester = object.__new__(SettingsTester)
    tester.credential_values = {"url": "https://tenant.example", "auth_type": "oauth"}

    ok, message = tester._test_sharepoint()

    assert ok is False
    assert "sign" in message.lower()


def test_sharepoint_oauth_with_token_skips_app_fields() -> None:
    tester = object.__new__(SettingsTester)
    tester.credential_values = {"url": "https://tenant.example", "auth_type": "oauth", "access_token": "t"}

    with patch("codemie.service.settings.settings_tester.SharePointTool._healthcheck") as check:
        ok, message = tester._test_sharepoint()

    check.assert_called_once()
    assert (ok, message) == (True, "")


# (handler, tool class patched in settings_tester, partial values, invalid values, valid values, partial_outcome)
# partial_outcome: "tool" = _validate_config names the empty fields, "validation" = the config does not build,
# "reaches" = no field is marked required, so a partial config reaches the healthcheck.
HANDLER_CASES = [
    pytest.param(
        "_test_xwiki",
        "ListWikisTool",
        {},
        {"url": 123, "token": "t"},
        {"url": "https://xwiki.example", "username": "u", "token": "t"},
        "reaches",
        id="xwiki",
    ),
    pytest.param(
        "_test_snow",
        "ServiceNowTableTool",
        {"url": "", "api_key": ""},
        {"url": "https://snow.example", "api_key": [SECRET]},
        {"url": "https://snow.example", "api_key": "k"},
        "tool",
        id="servicenow",
    ),
    pytest.param(
        "_test_sharepoint",
        "SharePointTool",
        {"url": "https://sp.example", "auth_type": "app", "tenant_id": "", "client_id": "", "client_secret": ""},
        {
            "url": "https://sp.example",
            "auth_type": "app",
            "tenant_id": "t",
            "client_id": "c",
            "client_secret": [SECRET],
        },
        {"url": "https://sp.example", "auth_type": "app", "tenant_id": "t", "client_id": "c", "client_secret": "s"},
        "tool",
        id="sharepoint",
    ),
    pytest.param(
        "_test_jira",
        "GenericJiraIssueTool",
        {},
        {"url": "https://jira.example", "token": [SECRET]},
        {"url": "https://jira.example", "username": "u@example.com", "token": "t"},
        "reaches",
        id="jira",
    ),
    pytest.param(
        "_test_confluence",
        "GenericConfluenceTool",
        {},
        {"url": "https://confluence.example", "token": [SECRET]},
        {"url": "https://confluence.example", "token": "t"},
        "reaches",
        id="confluence",
    ),
    pytest.param(
        "_test_kubernetes",
        "GenericKubernetesTool",
        {"url": "", "token": ""},
        {"url": "https://k8s.example", "token": [SECRET]},
        {"url": "https://k8s.example", "token": "t"},
        "tool",
        id="kubernetes",
    ),
    pytest.param(
        "_test_aws",
        "GenericAWSTool",
        {"region": "", "access_key_id": "", "secret_access_key": ""},
        {"region": "eu-west-1", "access_key_id": "AK", "secret_access_key": [SECRET]},
        {"region": "eu-west-1", "access_key_id": "AK", "secret_access_key": "s"},
        "tool",
        id="aws",
    ),
    pytest.param(
        "_test_gcp",
        "GenericGCPTool",
        {"service_account_key": ""},
        {"service_account_key": [SECRET]},
        {"service_account_key": "{}"},
        "tool",
        id="gcp",
    ),
    pytest.param(
        "_test_azure",
        "GenericAzureTool",
        {"subscription_id": "", "tenant_id": "", "client_id": "", "client_secret": ""},
        {"subscription_id": "s", "tenant_id": "t", "client_id": "c", "client_secret": [SECRET]},
        {"subscription_id": "s", "tenant_id": "t", "client_id": "c", "client_secret": "x"},
        "tool",
        id="azure",
    ),
    pytest.param(
        "_test_email",
        "EmailTool",
        {"url": ""},
        {"url": "smtp.example.com", "smtp_username": [SECRET]},
        {"url": "smtp.example.com"},
        "tool",
        id="email",
    ),
    pytest.param(
        "_test_zephyr",
        "ZephyrGenericTool",
        {"url": "https://z.example"},
        {"url": "https://z.example", "token": [SECRET]},
        {"url": "https://z.example", "token": "t"},
        "validation",
        id="zephyr",
    ),
    pytest.param(
        "_test_xray",
        "XrayGetTestsTool",
        {"base_url": "", "client_id": "", "client_secret": ""},
        {"base_url": "https://x.example", "client_id": "c", "client_secret": "s", "verify_ssl": 2},
        {"base_url": "https://x.example", "client_id": "c", "client_secret": "s"},
        "tool",
        id="xray",
    ),
    pytest.param(
        "_test_sonar",
        "SonarTool",
        {"url": "", "token": "", "sonar_project_name": ""},
        {"url": "https://s.example", "token": [SECRET], "sonar_project_name": "p"},
        {"url": "https://s.example", "token": "t", "sonar_project_name": "p"},
        "tool",
        id="sonar",
    ),
    pytest.param(
        "_test_report_portal",
        "GetAllLaunchesTool",
        {"url": "", "api_key": "", "project": ""},
        {"url": "https://rp.example", "api_key": "k", "project": [SECRET]},
        {"url": "https://rp.example", "api_key": "k", "project": "p"},
        "tool",
        id="report_portal",
    ),
    pytest.param(
        "_test_sql",
        "SQLTool",
        {"dialect": "postgres", "username": "u", "password": "p", "database_name": "d"},
        {
            "dialect": "postgres",
            "host": "db.example",
            "port": [SECRET],
            "username": "u",
            "password": "p",
            "database_name": "d",
        },
        {
            "dialect": "postgres",
            "host": "db.example",
            "port": "1521",
            "username": "u",
            "password": "p",
            "database_name": "d",
        },
        "validation",
        id="sql",
    ),
]


def _run_handler(handler_name: str, tool_name: str, values: dict[str, Any]) -> tuple[Any, Any]:
    """Run a handler with the tool's network call (``_healthcheck``) mocked, so ``_validate_config`` stays real."""
    tester = object.__new__(SettingsTester)
    tester.credential_values = dict(values)
    with patch(f"codemie.service.settings.settings_tester.{tool_name}._healthcheck") as healthcheck:
        result = getattr(tester, handler_name)()
    return result, healthcheck


@pytest.mark.parametrize(("handler", "tool", "partial", "invalid", "valid", "names_required"), HANDLER_CASES)
def test_partial_names_fields(
    handler: str, tool: str, partial: dict[str, Any], invalid: Any, valid: Any, names_required: str
) -> None:
    if names_required == "validation":
        with pytest.raises(ValidationError) as exc:
            _run_handler(handler, tool, partial)
        _assert_clean(humanize_error(exc.value))
        return
    result, healthcheck = _run_handler(handler, tool, partial)
    if names_required == "reaches":
        healthcheck.assert_called_once()
        return
    healthcheck.assert_not_called()
    ok, message = result
    assert ok is False
    assert message.startswith("Tool config is not set. Please provide ")
    _assert_clean(message)


@pytest.mark.parametrize(("handler", "tool", "partial", "invalid", "valid", "names_required"), HANDLER_CASES)
def test_invalid_raises_validation_error_without_values(
    handler: str, tool: str, partial: Any, invalid: dict[str, Any], valid: Any, names_required: str
) -> None:
    with pytest.raises(ValidationError) as exc:
        _run_handler(handler, tool, invalid)
    _assert_clean(humanize_error(exc.value))


@pytest.mark.parametrize(("handler", "tool", "partial", "invalid", "valid", "names_required"), HANDLER_CASES)
def test_valid_reaches_healthcheck(
    handler: str, tool: str, partial: Any, invalid: Any, valid: dict[str, Any], names_required: str
) -> None:
    result, healthcheck = _run_handler(handler, tool, valid)
    healthcheck.assert_called_once()
    assert result[0] is True


def test_report_portal_all_empty_names_each_field() -> None:
    """The reported bug: empty fields used to reach the client and fail with a 'NoneType' attribute error."""
    (ok, message), healthcheck = _run_handler(
        "_test_report_portal", "GetAllLaunchesTool", {"url": "", "api_key": "", "project": ""}
    )

    healthcheck.assert_not_called()
    assert ok is False
    assert message == "Tool config is not set. Please provide URL, API key, Project before using the tool."
