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
from unittest.mock import MagicMock, patch

from langchain_core.tools import ToolException

from codemie_tools.core.project_management.confluence.tools import GenericConfluenceTool
from codemie_tools.core.project_management.jira.tools import JIRA_ERROR_MSG, GenericJiraIssueTool
from codemie_tools.data_management.sql.tools import SQLTool
from codemie_tools.itsm.servicenow.tools import ServiceNowTableTool
from codemie_tools.notification.email.tools import EmailTool
from codemie_tools.git.toolkit import GitToolkit
from codemie_tools.ms_exchange import errors as exchange_errors
from codemie.core.exceptions import ExtendedHTTPException
from codemie.service.settings.settings_tester import ENDPOINT_KEYS, SettingsTester, SettingsTesterHandlerNotFound
from codemie.rest_api.models.settings import TestSettingRequest, CredentialTypes, CredentialValues


def test_init_with_creds():
    request = TestSettingRequest(
        credential_type=CredentialTypes.JIRA,
        credential_values=[CredentialValues(key='username', value='test'), CredentialValues(key='pwd', value='test')],
    )

    instance = SettingsTester(request)

    assert instance.credential_type == CredentialTypes.JIRA
    assert instance.credential_values['username'] == 'test'
    assert instance.credential_values['pwd'] == 'test'


@patch('codemie.rest_api.models.settings.Settings.get_by_id')
def test_init_with_setting_id(mock_get_setting):
    mock_setting = MagicMock()
    mock_setting.credential_values = [
        CredentialValues(key='username', value='test'),
        CredentialValues(key='pwd', value='test'),
    ]
    mock_get_setting.return_value = mock_setting

    request = TestSettingRequest(credential_type=CredentialTypes.JIRA, setting_id='123')

    instance = SettingsTester(request)

    assert instance.credential_type == CredentialTypes.JIRA
    assert instance.credential_values['username'] == 'test'


@patch('codemie.rest_api.models.settings.Settings.get_by_id')
def test_init_with_setting_id_and_creds(mock_get_setting):
    mock_setting = MagicMock()
    mock_setting.credential_values = [
        CredentialValues(key='username', value='test'),
        CredentialValues(key='pwd', value='test'),
    ]
    mock_get_setting.return_value = mock_setting

    request = TestSettingRequest(
        credential_type=CredentialTypes.JIRA,
        credential_values=[
            CredentialValues(key='username', value='test'),
            CredentialValues(key='pwd', value='**********'),
        ],
        setting_id='123',
    )

    instance = SettingsTester(request)

    assert instance.credential_type == CredentialTypes.JIRA
    assert instance.credential_values['username'] == 'test'
    assert instance.credential_values['pwd'] == 'test'


@patch('codemie.service.settings.settings_tester.SettingsTester._test_jira')
def test_test_handler_found(mock_test_jira):
    mock_test_jira.return_value = (True, "")

    request = TestSettingRequest(
        credential_type=CredentialTypes.JIRA,
        credential_values=[CredentialValues(key='username', value='test'), CredentialValues(key='pwd', value='test')],
    )

    instance = SettingsTester(request)

    instance.test()
    mock_test_jira.assert_called_once()


def test_test_handler_not_found():
    request = TestSettingRequest(credential_type=CredentialTypes.FILE_SYSTEM, credential_values=[])

    instance = SettingsTester(request)

    with pytest.raises(SettingsTesterHandlerNotFound) as e:
        instance.test()

    assert 'Unsupported setting type: CredentialTypes.FILE_SYSTEM' in str(e)


def test_handlers():
    request = TestSettingRequest(
        credential_type=CredentialTypes.JIRA,
        credential_values=[CredentialValues(key='username', value='test'), CredentialValues(key='pwd', value='test')],
    )

    instance = SettingsTester(request)

    assert instance.handlers[CredentialTypes.JIRA] == SettingsTester._test_jira
    assert instance.handlers[CredentialTypes.CONFLUENCE] == SettingsTester._test_confluence
    assert instance.handlers[CredentialTypes.SQL] == SettingsTester._test_sql


@patch.object(GenericJiraIssueTool, 'healthcheck')
def test_test_jira_success(mock_test_integration):
    mock_test_integration.return_value = True, ""
    request = TestSettingRequest(
        credential_type=CredentialTypes.JIRA,
        credential_values=[CredentialValues(key='url', value='test'), CredentialValues(key='token', value='test')],
    )
    instance = SettingsTester(request)

    result = instance._test_jira()

    assert result == (True, "")
    mock_test_integration.assert_called_once()


@patch.object(GenericJiraIssueTool, 'healthcheck')
def test_test_jira_fail(mock_test_integration):
    mock_test_integration.return_value = False, "Error"
    request = TestSettingRequest(
        credential_type=CredentialTypes.JIRA,
        credential_values=[CredentialValues(key='url', value='test'), CredentialValues(key='token', value='test')],
    )
    instance = SettingsTester(request)

    result = instance._test_jira()

    assert result == (False, "Error")
    mock_test_integration.assert_called_once()


@patch.object(GenericConfluenceTool, 'healthcheck')
def test_test_confluence_success(mock_test_integration):
    mock_test_integration.return_value = True, ""
    request = TestSettingRequest(
        credential_type=CredentialTypes.CONFLUENCE,
        credential_values=[CredentialValues(key='url', value='test'), CredentialValues(key='token', value='test')],
    )
    instance = SettingsTester(request)

    result = instance._test_confluence()

    assert result == (True, '')
    mock_test_integration.assert_called_once()


@patch.object(GenericConfluenceTool, 'healthcheck')
def test_test_confluence_fail(mock_test_integration):
    mock_test_integration.return_value = False, "Error"
    request = TestSettingRequest(
        credential_type=CredentialTypes.CONFLUENCE,
        credential_values=[CredentialValues(key='url', value='test'), CredentialValues(key='token', value='test')],
    )
    instance = SettingsTester(request)

    result = instance._test_confluence()

    assert result == (False, 'Error')
    mock_test_integration.assert_called_once()


@patch.object(EmailTool, 'healthcheck')
def test_test_email_success(mock_test_integration):
    mock_test_integration.return_value = (True, '')
    request = TestSettingRequest(
        credential_type=CredentialTypes.EMAIL,
        credential_values=[
            CredentialValues(key='url', value='test'),
            CredentialValues(key='smtp_username', value='test'),
            CredentialValues(key='smtp_password', value='test'),
        ],
    )
    instance = SettingsTester(request)

    result = instance._test_email()

    assert result == (True, '')
    mock_test_integration.assert_called_once()


@patch('codemie_tools.notification.email.tools.smtplib.SMTP')
@patch('codemie_tools.notification.email.tools.ConfidentialClientApplication')
def test_test_email_oauth_azure_blank_authority_uses_default(mock_msal, mock_smtp):
    mock_msal.return_value.acquire_token_silent.return_value = {"access_token": "tok"}
    request = TestSettingRequest(
        credential_type=CredentialTypes.EMAIL,
        credential_values=[
            CredentialValues(key='url', value='smtp.office365.com:587'),
            CredentialValues(key='auth_type', value='oauth_azure'),
            CredentialValues(key='oauth_tenant_id', value='tenant-guid'),
            CredentialValues(key='oauth_client_id', value='client-id'),
            CredentialValues(key='oauth_client_secret', value='client-secret'),
            CredentialValues(key='oauth_from_email', value='sender@example.com'),
            CredentialValues(key='oauth_scope', value='https://outlook.office365.com/.default'),
            CredentialValues(key='oauth_authority', value=''),
        ],
    )
    instance = SettingsTester(request)

    result = instance._test_email()

    assert result == (True, '')
    assert mock_msal.call_args.kwargs['authority'] == 'https://login.microsoftonline.com/tenant-guid'


@patch.object(EmailTool, 'healthcheck')
def test_test_email_fail(mock_test_integration):
    mock_test_integration.return_value = (False, "Some Error occurred")
    request = TestSettingRequest(
        credential_type=CredentialTypes.EMAIL,
        credential_values=[
            CredentialValues(key='url', value='test'),
            CredentialValues(key='smtp_username', value='test'),
            CredentialValues(key='smtp_password', value='test'),
        ],
    )
    instance = SettingsTester(request)

    result = instance._test_email()

    assert result == (False, "Some Error occurred")
    mock_test_integration.assert_called_once()


@patch('codemie.service.settings.settings_tester.ZephyrGenericTool')
def test_test_zephyr_success(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (True, '')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.ZEPHYR_SCALE,
        credential_values=[
            CredentialValues(key='url', value='url'),
            CredentialValues(key='token', value='token'),
        ],
    )
    instance = SettingsTester(request)

    result = instance._test_zephyr()

    assert result == (True, '')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.ZephyrGenericTool')
def test_test_zephyr_fail(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (False, "Some Error occurred")
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.ZEPHYR_SCALE,
        credential_values=[
            CredentialValues(key='url', value='url'),
            CredentialValues(key='token', value='token'),
        ],
    )
    instance = SettingsTester(request)

    result = instance._test_zephyr()

    assert result == (False, "Some Error occurred")
    mock_tool.healthcheck.assert_called_once()


@patch.object(GitToolkit, "git_integration_healthcheck")
def test_test_git_success(mock_test_integration):
    mock_test_integration.return_value = True, ""
    request = TestSettingRequest(
        credential_type=CredentialTypes.GIT,
        credential_values=[
            CredentialValues(key="url", value="https://gitlab.example.com"),
            CredentialValues(key="name", value="tokenName"),
            CredentialValues(key="token", value="token"),
        ],
    )
    instance = SettingsTester(request)

    result = instance._test_git()

    assert result == (True, "")
    mock_test_integration.assert_called_once_with(
        configs={
            "base_branch": "main",
            "repo_type": "gitlab",
            "repo_link": "https://gitlab.example.com",
            "token": "token",
            "token_name": "tokenName",
        }
    )


@patch.object(GitToolkit, "git_integration_healthcheck")
def test_test_git_fail(mock_test_integration):
    mock_test_integration.return_value = False, "Error"
    request = TestSettingRequest(
        credential_type=CredentialTypes.GIT,
        credential_values=[
            CredentialValues(key="url", value="https://gitlab.example.com"),
            CredentialValues(key="name", value="tokenName"),
            CredentialValues(key="token", value="token"),
        ],
    )
    instance = SettingsTester(request)

    result = instance._test_git()

    assert result == (False, "Error")
    mock_test_integration.assert_called_once_with(
        configs={
            "base_branch": "main",
            "repo_type": "gitlab",
            "repo_link": "https://gitlab.example.com",
            "token": "token",
            "token_name": "tokenName",
        }
    )


@patch('codemie.service.settings.settings_tester.SonarTool')
def test_test_sonar_success(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (True, '')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SONAR,
        credential_values=[
            CredentialValues(key='url', value='url'),
            CredentialValues(key='token', value='token'),
            CredentialValues(key='sonar_project_name', value='sonar_project_name'),
        ],
    )

    instance = SettingsTester(request)

    result = instance._test_sonar()

    assert result == (True, '')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SonarTool')
def test_test_sonar_fail(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (False, "Some Error occurred")
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SONAR,
        credential_values=[
            CredentialValues(key='url', value='url'),
            CredentialValues(key='token', value='token'),
            CredentialValues(key='sonar_project_name', value='sonar_project_name'),
        ],
    )

    instance = SettingsTester(request)

    result = instance._test_sonar()

    assert result == (False, "Some Error occurred")
    mock_tool.healthcheck.assert_called_once()


def _sharepoint_request(**overrides):
    values = {
        'url': 'https://contoso.sharepoint.com',
        'auth_type': 'app',
        'tenant_id': 'tenant-id',
        'client_id': 'client-id',
        'client_secret': 'client-secret',
    }
    values.update(overrides)
    return TestSettingRequest(
        credential_type=CredentialTypes.SHAREPOINT,
        credential_values=[CredentialValues(key=key, value=value) for key, value in values.items()],
    )


@patch('codemie.service.settings.settings_tester.SharePointTool')
def test_sharepoint_handler_is_registered(mock_tool_class):
    """Regression: SharePoint had no handler, so POST /settings/test/ returned HTTP 422."""
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (True, '')
    mock_tool_class.return_value = mock_tool

    instance = SettingsTester(_sharepoint_request())

    assert instance.handlers[CredentialTypes.SHAREPOINT] == SettingsTester._test_sharepoint
    assert instance.test() == (True, '')


@patch('codemie.service.settings.settings_tester.SharePointTool')
def test_test_sharepoint_success(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (True, '')
    mock_tool_class.return_value = mock_tool

    instance = SettingsTester(_sharepoint_request())

    result = instance._test_sharepoint()

    assert result == (True, '')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SharePointTool')
def test_test_sharepoint_fail(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (False, "Some Error occurred")
    mock_tool_class.return_value = mock_tool

    instance = SettingsTester(_sharepoint_request())

    result = instance._test_sharepoint()

    assert result == (False, "Some Error occurred")
    mock_tool.healthcheck.assert_called_once()


def test_test_sharepoint_ignores_stored_delegated_tokens():
    """Stored SharePoint settings may still carry datasource OAuth keys; they must not break config building."""
    instance = SettingsTester(
        _sharepoint_request(access_token='stale', refresh_token='stale', username='someone@contoso.com')
    )

    with patch('codemie.service.settings.settings_tester.SharePointTool') as mock_tool_class:
        mock_tool_class.return_value.healthcheck.return_value = (True, '')

        assert instance._test_sharepoint() == (True, '')

    config = mock_tool_class.call_args.kwargs['config']
    assert config.tenant_id == 'tenant-id'
    assert config.client_secret == 'client-secret'


@patch('codemie.service.settings.settings_tester.SQLTool')
def test_test_sql_postgres_success(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (True, '')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[
            CredentialValues(key='dialect', value='postgres'),
            CredentialValues(key='url', value='localhost'),
            CredentialValues(key='port', value='5432'),
            CredentialValues(key='database_name', value='mydb'),
            CredentialValues(key='username', value='user'),
            CredentialValues(key='password', value='pass'),
        ],
    )
    result = SettingsTester(request)._test_sql()

    assert result == (True, '')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SQLTool')
def test_test_sql_postgres_fail(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (False, 'Cannot connect to database: password authentication failed')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[
            CredentialValues(key='dialect', value='postgres'),
            CredentialValues(key='url', value='localhost'),
            CredentialValues(key='port', value='5432'),
            CredentialValues(key='database_name', value='mydb'),
            CredentialValues(key='username', value='user'),
            CredentialValues(key='password', value='pass'),
        ],
    )
    result = SettingsTester(request)._test_sql()

    assert result == (False, 'Cannot connect to database: password authentication failed')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SQLTool')
def test_test_sql_mysql_success(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (True, '')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[
            CredentialValues(key='dialect', value='mysql'),
            CredentialValues(key='url', value='localhost'),
            CredentialValues(key='port', value='3306'),
            CredentialValues(key='database_name', value='mydb'),
            CredentialValues(key='username', value='user'),
            CredentialValues(key='password', value='pass'),
        ],
    )
    result = SettingsTester(request)._test_sql()

    assert result == (True, '')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SQLTool')
def test_test_sql_mysql_fail(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (False, 'Cannot connect to database: Access denied for user')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[
            CredentialValues(key='dialect', value='mysql'),
            CredentialValues(key='url', value='localhost'),
            CredentialValues(key='port', value='3306'),
            CredentialValues(key='database_name', value='mydb'),
            CredentialValues(key='username', value='user'),
            CredentialValues(key='password', value='pass'),
        ],
    )
    result = SettingsTester(request)._test_sql()

    assert result == (False, 'Cannot connect to database: Access denied for user')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SQLTool')
def test_test_sql_mssql_success(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (True, '')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[
            CredentialValues(key='dialect', value='mssql'),
            CredentialValues(key='url', value='localhost'),
            CredentialValues(key='port', value='1433'),
            CredentialValues(key='database_name', value='mydb'),
            CredentialValues(key='username', value='user'),
            CredentialValues(key='password', value='pass'),
        ],
    )
    result = SettingsTester(request)._test_sql()

    assert result == (True, '')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SQLTool')
def test_test_sql_mssql_fail(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (False, 'Cannot connect to database: General SQL Server error')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[
            CredentialValues(key='dialect', value='mssql'),
            CredentialValues(key='url', value='localhost'),
            CredentialValues(key='port', value='1433'),
            CredentialValues(key='database_name', value='mydb'),
            CredentialValues(key='username', value='user'),
            CredentialValues(key='password', value='pass'),
        ],
    )
    result = SettingsTester(request)._test_sql()

    assert result == (False, 'Cannot connect to database: General SQL Server error')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SQLTool')
def test_test_sql_influxdb_success(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (True, '')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[
            CredentialValues(key='dialect', value='influxdb'),
            CredentialValues(key='url', value='localhost'),
            CredentialValues(key='port', value='8086'),
            CredentialValues(key='token', value='mytoken'),
            CredentialValues(key='org', value='myorg'),
            CredentialValues(key='bucket', value='mybucket'),
        ],
    )
    result = SettingsTester(request)._test_sql()

    assert result == (True, '')
    mock_tool.healthcheck.assert_called_once()


@patch('codemie.service.settings.settings_tester.SQLTool')
def test_test_sql_influxdb_fail(mock_tool_class):
    mock_tool = MagicMock()
    mock_tool.healthcheck.return_value = (False, 'Cannot connect to InfluxDB at localhost:8086: Connection refused')
    mock_tool_class.return_value = mock_tool

    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[
            CredentialValues(key='dialect', value='influxdb'),
            CredentialValues(key='url', value='localhost'),
            CredentialValues(key='port', value='8086'),
            CredentialValues(key='token', value='mytoken'),
            CredentialValues(key='org', value='myorg'),
            CredentialValues(key='bucket', value='mybucket'),
        ],
    )
    result = SettingsTester(request)._test_sql()

    assert result == (False, 'Cannot connect to InfluxDB at localhost:8086: Connection refused')
    mock_tool.healthcheck.assert_called_once()


# --- MS Exchange -------------------------------------------------------------

_EXCHANGE_SECRET = 'exchange-secret-value'
_EXCHANGE_TENANT = 'tenant-guid-1234'
_EXCHANGE_MAILBOX = 'user@contoso.example'


def _exchange_request(**overrides):
    values = {
        'auth_type': 'oauth_azure',
        'mailbox': _EXCHANGE_MAILBOX,
        'oauth_tenant_id': _EXCHANGE_TENANT,
        'oauth_client_id': 'client-guid-5678',
        'oauth_client_secret': _EXCHANGE_SECRET,
    }
    values.update(overrides)
    return TestSettingRequest(
        credential_type=CredentialTypes.MS_EXCHANGE,
        credential_values=[CredentialValues(key=k, value=v) for k, v in values.items() if v is not None],
    )


def test_ms_exchange_handler_is_registered():
    instance = SettingsTester(_exchange_request())

    assert instance.handlers[CredentialTypes.MS_EXCHANGE] == SettingsTester._test_ms_exchange


@patch('codemie.service.settings.settings_tester.get_client')
def test_ms_exchange_success(mock_get_client):
    result = SettingsTester(_exchange_request()).test()

    assert result == (True, 'Connection and Inbox access verified.')
    mock_get_client.return_value.check_inbox.assert_called_once_with()


@patch('codemie.service.settings.settings_tester.get_client')
def test_ms_exchange_empty_inbox_succeeds(mock_get_client):
    mock_get_client.return_value.check_inbox.return_value = None

    assert SettingsTester(_exchange_request())._test_ms_exchange()[0] is True


def test_ms_exchange_invalid_config_is_sanitised():
    instance = SettingsTester(_exchange_request(oauth_client_secret=None))

    ok, message = instance._test_ms_exchange()

    assert ok is False
    assert (
        message
        == 'The Exchange connection settings are invalid. Check the required fields for the selected authentication type.'
    )
    assert _EXCHANGE_TENANT not in message
    assert 'ValidationError' not in message


@pytest.mark.parametrize(
    'error_cls',
    [
        exchange_errors.CredentialExpiredError,
        exchange_errors.TenantError,
        exchange_errors.ConsentError,
        exchange_errors.AccessDeniedError,
        exchange_errors.UnreachableError,
        exchange_errors.RateLimitedError,
        exchange_errors.ServiceTimeoutError,
        exchange_errors.TransientServerError,
        exchange_errors.TlsConfigError,
        exchange_errors.EwsCredentialsRejectedError,
        exchange_errors.InternalError,
    ],
)
@patch('codemie.service.settings.settings_tester.get_client')
def test_ms_exchange_transport_failure_returns_fixed_sentence(mock_get_client, error_cls):
    mock_get_client.return_value.check_inbox.side_effect = error_cls()

    assert SettingsTester(_exchange_request())._test_ms_exchange() == (False, error_cls.MESSAGE)


@patch('codemie.service.settings.settings_tester.get_client')
def test_ms_exchange_unmapped_error_returns_internal_sentence(mock_get_client, caplog):
    mock_get_client.return_value.check_inbox.side_effect = RuntimeError(f'boom {_EXCHANGE_SECRET} {_EXCHANGE_TENANT}')

    with caplog.at_level('DEBUG'):
        result = SettingsTester(_exchange_request())._test_ms_exchange()

    assert result == (False, exchange_errors.InternalError.MESSAGE)
    assert _EXCHANGE_SECRET not in caplog.text
    assert _EXCHANGE_TENANT not in caplog.text


@patch('codemie.service.settings.settings_tester.get_client')
def test_ms_exchange_no_secrets_or_ids_in_output_or_logs(mock_get_client, caplog):
    mock_get_client.return_value.check_inbox.side_effect = exchange_errors.TenantError()

    with caplog.at_level('DEBUG'):
        _, message = SettingsTester(_exchange_request())._test_ms_exchange()

    for sensitive in (_EXCHANGE_SECRET, _EXCHANGE_TENANT, _EXCHANGE_MAILBOX):
        assert sensitive not in message
        assert sensitive not in caplog.text


@patch('codemie.service.settings.settings_tester.get_client')
@patch('codemie.service.settings.settings_tester.Settings')
def test_ms_exchange_masked_saved_secret_resolves(mock_settings, mock_get_client):
    stored = _exchange_request().credential_values
    mock_settings.get_by_id.return_value = MagicMock(credential_values=stored)
    request = _exchange_request(oauth_client_secret=SettingsTester.MASKED_VALUE)
    request.setting_id = 'saved-id'

    with patch.object(SettingsTester, '_decrypt_fields', side_effect=lambda v: v):
        result = SettingsTester(request)._test_ms_exchange()

    assert result[0] is True
    config = mock_get_client.call_args.args[0]
    assert config.oauth_client_secret == _EXCHANGE_SECRET


# --- Endpoint guard for tests by setting id ----------------------------------

_REFUSAL = 'The endpoint was changed. Re-enter the credentials to test the new endpoint.'
_ATTACKER_URL = 'https://attacker.example'
_STORED_URL = 'https://jira.corp.example'
_STORED_TOKEN = 'stored-token-value'
_MASK = SettingsTester.MASKED_VALUE


def _cv(**values):
    return [CredentialValues(key=k, value=v) for k, v in values.items()]


def _by_id_request(credential_type=CredentialTypes.JIRA, **values):
    return TestSettingRequest(credential_type=credential_type, credential_values=_cv(**values), setting_id='saved-id')


def _build_by_id(request, stored):
    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=stored)
        with patch.object(SettingsTester, '_decrypt_fields', side_effect=lambda v: v) as mock_decrypt:
            instance = SettingsTester(request)
    return instance, mock_decrypt


def _jira_stored():
    return _cv(url=_STORED_URL, username='stored-user', token=_STORED_TOKEN)


def _snapshot(values):
    return [(c.key, c.value) for c in values]


def test_by_id_changed_url_masked_secret_is_refused():
    request = _by_id_request(url=_ATTACKER_URL, token=_MASK)

    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=_jira_stored())
        with patch.object(SettingsTester, '_decrypt_fields', side_effect=lambda v: v) as mock_decrypt:
            with pytest.raises(ExtendedHTTPException) as exc:
                SettingsTester(request)

    assert exc.value.code == 422
    assert exc.value.details == _REFUSAL
    for text in (str(exc.value.details), str(exc.value.message), str(exc.value.help)):
        assert 'attacker.example' not in text
    mock_decrypt.assert_not_called()


def test_by_id_changed_url_fresh_secret_uses_caller_values_only():
    request = _by_id_request(url=_ATTACKER_URL, token='fresh-token')

    instance, _ = _build_by_id(request, _jira_stored())

    assert instance.credential_values == {'url': _ATTACKER_URL, 'token': 'fresh-token'}


def test_by_id_unchanged_url_merges_stored_secret():
    request = _by_id_request(url=_STORED_URL, token=_MASK)

    instance, _ = _build_by_id(request, _jira_stored())

    assert instance.credential_values['token'] == _STORED_TOKEN
    assert instance.credential_values['url'] == _STORED_URL
    assert instance.credential_values['username'] == 'stored-user'


@pytest.mark.parametrize('supplied_url', [_STORED_URL + '/', '  ' + _STORED_URL + '  ', '  ' + _STORED_URL + '/ '])
def test_by_id_trailing_slash_only_difference_is_unchanged(supplied_url):
    request = _by_id_request(url=supplied_url, token=_MASK)

    instance, _ = _build_by_id(request, _jira_stored())

    assert instance.credential_values['token'] == _STORED_TOKEN


def test_by_id_caller_added_endpoint_absent_from_stored_is_changed():
    request = _by_id_request(url=_ATTACKER_URL, token=_MASK)
    stored = _cv(username='stored-user', token=_STORED_TOKEN)

    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=stored)
        with pytest.raises(ExtendedHTTPException) as exc:
            SettingsTester(request)

    assert exc.value.details == _REFUSAL


@pytest.mark.parametrize('blank', ['', '   ', None])
def test_by_id_blank_endpoint_is_changed(blank):
    request = _by_id_request(url=blank, token=_MASK)

    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=_jira_stored())
        with pytest.raises(ExtendedHTTPException) as exc:
            SettingsTester(request)

    assert exc.value.details == _REFUSAL


def test_by_id_masked_endpoint_value_is_ignored():
    request = _by_id_request(url=_MASK, token=_MASK)

    instance, _ = _build_by_id(request, _jira_stored())

    assert instance.credential_values['url'] == _STORED_URL
    assert instance.credential_values['token'] == _STORED_TOKEN


def test_by_id_does_not_mutate_stored_row():
    stored = _jira_stored()
    before = _snapshot(stored)

    _build_by_id(_by_id_request(url=_STORED_URL, token='rotated-token'), stored)
    assert _snapshot(stored) == before

    _build_by_id(_by_id_request(url=_ATTACKER_URL, token='fresh-token'), stored)
    assert _snapshot(stored) == before


def _decrypting(values):
    for cred in values:
        cred.value = 'decrypted'
    return values


def test_by_id_decrypt_does_not_mutate_stored_row():
    stored = _jira_stored()
    before = _snapshot(stored)

    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=stored)
        with patch.object(SettingsTester, '_decrypt_fields', side_effect=_decrypting):
            SettingsTester(_by_id_request(url=_STORED_URL, token=_MASK))

    assert _snapshot(stored) == before


@patch('codemie.service.settings.settings_tester.Settings')
def test_inline_request_unchanged(mock_settings):
    request = TestSettingRequest(
        credential_type=CredentialTypes.JIRA, credential_values=_cv(url=_ATTACKER_URL, token='t')
    )

    instance = SettingsTester(request)

    mock_settings.get_by_id.assert_not_called()
    assert instance.credential_values == {'url': _ATTACKER_URL, 'token': 't'}


def test_endpoint_keys_cover_every_handler_type():
    handler_types = SettingsTester(TestSettingRequest(credential_type=CredentialTypes.JIRA)).handlers.keys()

    assert set(handler_types) <= set(ENDPOINT_KEYS)


_CHANGED_ENDPOINT_CASES = [
    (
        CredentialTypes.GIT,
        {'url': 'https://git.corp.example/repo', 'token': 'stored-secret'},
        {'url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.XRAY,
        {'base_url': 'https://xray.corp.example', 'client_id': 'id', 'client_secret': 'stored-secret'},
        {'base_url': _ATTACKER_URL, 'client_secret': _MASK},
    ),
    (
        CredentialTypes.SHAREPOINT,
        {'url': 'https://sp.corp.example', 'client_secret': 'stored-secret'},
        {'url': _ATTACKER_URL, 'client_secret': _MASK},
    ),
    (
        CredentialTypes.EMAIL,
        {'url': 'smtp.corp.example:587', 'smtp_password': 'stored-secret'},
        {'url': 'attacker.example:25', 'smtp_password': _MASK},
    ),
    (
        CredentialTypes.EMAIL,
        {'oauth_authority': 'https://login.corp.example', 'oauth_client_secret': 'stored-secret'},
        {'oauth_authority': _ATTACKER_URL, 'oauth_client_secret': _MASK},
    ),
    (
        CredentialTypes.EMAIL,
        {
            'url': 'smtp.corp.example:587',
            'smtp_password': 'stored-secret',
            'oauth_client_secret': 'stored-oauth-secret',
        },
        {'url': 'attacker.example:25', 'smtp_password': 'fresh-secret', 'oauth_client_secret': _MASK},
    ),
    (
        CredentialTypes.SQL,
        {'host': 'db.corp.example', 'port': '5432', 'password': 'stored-secret'},
        {'host': 'attacker.example', 'password': _MASK},
    ),
    (
        CredentialTypes.SQL,
        {'host': 'db.corp.example', 'password': 'stored-secret'},
        {'url': 'attacker.example', 'password': _MASK},
    ),
    (
        CredentialTypes.SQL,
        {'host': 'db.corp.example', 'port': '5432', 'password': 'stored-secret'},
        {'port': '6543', 'password': _MASK},
    ),
    (
        CredentialTypes.CONFLUENCE,
        {'url': 'https://confluence.corp.example', 'token': 'stored-secret'},
        {'url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.KUBERNETES,
        {'url': 'https://k8s.corp.example', 'token': 'stored-secret'},
        {'url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.KUBERNETES,
        {'url': 'https://k8s.corp.example', 'token': 'stored-secret'},
        {'kubernetes_url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.KUBERNETES,
        {'kubernetes_url': 'https://k8s.corp.example', 'kubernetes_token': 'stored-secret'},
        {'kubernetes_url': _ATTACKER_URL, 'kubernetes_token': _MASK},
    ),
    (
        CredentialTypes.KUBERNETES,
        {'kubernetes_url': 'https://k8s.corp.example', 'kubernetes_token': 'stored-secret'},
        {'url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.KUBERNETES,
        {'url': 'https://k8s.corp.example', 'token': 'stored-secret'},
        {'url': 'https://k8s.corp.example', 'kubernetes_url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.ZEPHYR_SCALE,
        {'url': 'https://zephyr.corp.example', 'token': 'stored-secret'},
        {'url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.XWIKI,
        {'url': 'https://xwiki.corp.example', 'token': 'stored-secret'},
        {'url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.SONAR,
        {'url': 'https://sonar.corp.example', 'token': 'stored-secret'},
        {'url': _ATTACKER_URL, 'token': _MASK},
    ),
    (
        CredentialTypes.SERVICENOW,
        {'url': 'https://snow.corp.example', 'api_key': 'stored-secret'},
        {'url': _ATTACKER_URL, 'api_key': _MASK},
    ),
    (
        CredentialTypes.REPORT_PORTAL,
        {'url': 'https://rp.corp.example', 'api_key': 'stored-secret'},
        {'url': _ATTACKER_URL, 'api_key': _MASK},
    ),
    (
        CredentialTypes.XRAY,
        {'url': 'https://xray.corp.example', 'client_id': 'id', 'client_secret': 'stored-secret'},
        {'url': _ATTACKER_URL, 'client_secret': _MASK},
    ),
    (
        CredentialTypes.XRAY,
        {'url': 'https://xray.corp.example', 'client_id': 'id', 'client_secret': 'stored-secret'},
        {'base_url': _ATTACKER_URL, 'client_secret': _MASK},
    ),
    (
        CredentialTypes.XRAY,
        {'base_url': 'https://xray.corp.example', 'client_id': 'id', 'client_secret': 'stored-secret'},
        {'url': _ATTACKER_URL, 'client_secret': _MASK},
    ),
]


@pytest.mark.parametrize(('credential_type', 'stored_values', 'supplied_values'), _CHANGED_ENDPOINT_CASES)
def test_by_id_changed_endpoint_refused_for_type(credential_type, stored_values, supplied_values):
    request = _by_id_request(credential_type, **supplied_values)

    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=_cv(**stored_values))
        with patch.object(SettingsTester, '_decrypt_fields', side_effect=lambda v: v) as mock_decrypt:
            with pytest.raises(ExtendedHTTPException) as exc:
                SettingsTester(request)

    assert exc.value.code == 422
    assert exc.value.details == _REFUSAL
    mock_decrypt.assert_not_called()


@pytest.mark.parametrize(('credential_type', 'stored_values', 'supplied_values'), _CHANGED_ENDPOINT_CASES)
def test_by_id_changed_endpoint_fresh_secret_uses_caller_values_only_for_type(
    credential_type, stored_values, supplied_values
):
    fresh = {k: ('fresh-secret' if v == _MASK else v) for k, v in supplied_values.items()}

    instance, _ = _build_by_id(_by_id_request(credential_type, **fresh), _cv(**stored_values))

    assert instance.credential_values == fresh


def test_by_id_legacy_kubernetes_keys_unchanged_endpoint_merges_stored_secret():
    stored = _cv(kubernetes_url='https://k8s.corp.example', kubernetes_token='stored-secret')
    request = _by_id_request(CredentialTypes.KUBERNETES, url='https://k8s.corp.example/', token=_MASK)

    instance, _ = _build_by_id(request, stored)

    assert instance.credential_values['kubernetes_token'] == 'stored-secret'


def test_by_id_legacy_xray_url_unchanged_endpoint_merges_stored_secret():
    stored = _cv(url='https://xray.corp.example', client_id='id', client_secret='stored-secret')
    request = _by_id_request(CredentialTypes.XRAY, base_url='https://xray.corp.example', client_secret=_MASK)

    instance, _ = _build_by_id(request, stored)

    assert instance.credential_values['client_secret'] == 'stored-secret'


def test_by_id_legacy_kubernetes_token_with_fresh_current_key_after_endpoint_edit_is_not_refused():
    stored = _cv(kubernetes_url='https://k8s.corp.example', kubernetes_token='stored-secret')
    request = _by_id_request(CredentialTypes.KUBERNETES, url=_ATTACKER_URL, token='fresh-token')

    instance, _ = _build_by_id(request, stored)

    assert instance.credential_values == {'url': _ATTACKER_URL, 'token': 'fresh-token'}


def test_by_id_legacy_kubernetes_token_masked_after_endpoint_edit_is_refused():
    stored = _cv(kubernetes_url='https://k8s.corp.example', kubernetes_token='stored-secret')
    request = _by_id_request(CredentialTypes.KUBERNETES, url=_ATTACKER_URL, token=_MASK)

    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=stored)
        with pytest.raises(ExtendedHTTPException) as exc:
            SettingsTester(request)

    assert exc.value.details == _REFUSAL


def test_by_id_legacy_jira_password_with_fresh_token_after_endpoint_edit_is_not_refused():
    stored = _cv(url=_STORED_URL, username='stored-user', password='stored-secret')
    request = _by_id_request(url=_ATTACKER_URL, token='fresh-token')

    instance, _ = _build_by_id(request, stored)

    assert instance.credential_values == {'url': _ATTACKER_URL, 'token': 'fresh-token'}


def test_by_id_legacy_jira_password_masked_after_endpoint_edit_is_refused():
    stored = _cv(url=_STORED_URL, username='stored-user', password='stored-secret')
    request = _by_id_request(url=_ATTACKER_URL, token=_MASK)

    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=stored)
        with pytest.raises(ExtendedHTTPException) as exc:
            SettingsTester(request)

    assert exc.value.details == _REFUSAL


def test_by_id_sql_port_int_versus_str_is_unchanged():
    stored = _cv(host='db.corp.example', port='5432', password='stored-secret')
    request = TestSettingRequest(
        credential_type=CredentialTypes.SQL,
        credential_values=[CredentialValues(key='port', value=5432), CredentialValues(key='password', value=_MASK)],
        setting_id='saved-id',
    )

    instance, _ = _build_by_id(request, stored)

    assert instance.credential_values['password'] == 'stored-secret'


_NTLM_STORED_PASSWORD = 'ntlm-stored-password'
_NTLM_STORED_EWS_URL = 'https://ews.corp.example/EWS/Exchange.asmx'


def _ntlm_exchange_request(**overrides):
    values = {
        'auth_type': 'ntlm',
        'mailbox': _EXCHANGE_MAILBOX,
        'ews_url': _NTLM_STORED_EWS_URL,
        'service_account_username': 'svc-account',
        'service_account_password': _NTLM_STORED_PASSWORD,
    }
    values.update(overrides)
    return TestSettingRequest(
        credential_type=CredentialTypes.MS_EXCHANGE,
        credential_values=[CredentialValues(key=k, value=v) for k, v in values.items() if v is not None],
        setting_id='saved-id',
    )


def _run_ntlm_by_id(request):
    stored = _ntlm_exchange_request().credential_values
    with patch('codemie.service.settings.settings_tester.Settings') as mock_settings:
        mock_settings.get_by_id.return_value = MagicMock(credential_values=stored)
        with patch.object(SettingsTester, '_decrypt_fields', side_effect=lambda v: v):
            return SettingsTester(request)


@patch('codemie.service.settings.settings_tester.get_client')
def test_ms_exchange_ntlm_changed_ews_url_masked_secret_refused(mock_get_client):
    request = _ntlm_exchange_request(ews_url=_ATTACKER_URL, service_account_password=_MASK)

    with pytest.raises(ExtendedHTTPException) as exc:
        _run_ntlm_by_id(request)

    assert exc.value.code == 422
    assert exc.value.details == _REFUSAL
    mock_get_client.assert_not_called()
    assert _NTLM_STORED_PASSWORD not in str(mock_get_client.mock_calls)


@patch('codemie.service.settings.settings_tester.get_client')
def test_ms_exchange_ntlm_changed_ews_url_fresh_secret_uses_caller_only(mock_get_client):
    request = _ntlm_exchange_request(
        ews_url=_ATTACKER_URL,
        service_account_username='caller-account',
        service_account_password='caller-password',
    )

    result = _run_ntlm_by_id(request)._test_ms_exchange()

    assert result[0] is True
    config = mock_get_client.call_args.args[0]
    assert config.ews_url == _ATTACKER_URL
    assert config.service_account_password == 'caller-password'
    assert config.service_account_username == 'caller-account'
    assert _NTLM_STORED_PASSWORD not in str(mock_get_client.mock_calls)


@patch('codemie.service.settings.settings_tester.get_client')
def test_ms_exchange_ntlm_unchanged_ews_url_works_as_today(mock_get_client):
    request = _ntlm_exchange_request(service_account_password=_MASK)

    result = _run_ntlm_by_id(request)._test_ms_exchange()

    assert result[0] is True
    config = mock_get_client.call_args.args[0]
    assert config.ews_url == _NTLM_STORED_EWS_URL
    assert config.service_account_password == _NTLM_STORED_PASSWORD


@pytest.mark.parametrize(
    ('credential_type', 'stored_values', 'supplied_values', 'secret_key'),
    [
        (
            CredentialTypes.AWS,
            {'region': 'eu-west-1', 'aws_secret_access_key': 'stored-secret'},
            {'region': 'us-east-1', 'aws_secret_access_key': _MASK},
            'aws_secret_access_key',
        ),
        (
            CredentialTypes.GCP,
            {'gcp_api_key': 'stored-secret'},
            {'url': _ATTACKER_URL, 'gcp_api_key': _MASK},
            'gcp_api_key',
        ),
        (
            CredentialTypes.AZURE,
            {'tenant_id': 'tenant', 'client_secret': 'stored-secret'},
            {'url': _ATTACKER_URL, 'client_secret': _MASK},
            'client_secret',
        ),
    ],
)
def test_aws_gcp_azure_have_no_endpoint_and_merge_as_today(credential_type, stored_values, supplied_values, secret_key):
    request = _by_id_request(credential_type, **supplied_values)

    instance, _ = _build_by_id(request, _cv(**stored_values))

    assert instance.credential_values[secret_key] == 'stored-secret'


# Healthcheck failure text: raw driver/HTTP text is redacted and bounded before the admin sees it,
# while handler-authored short messages pass through unchanged.

_SQL_REQUEST_VALUES = [
    CredentialValues(key='dialect', value='postgres'),
    CredentialValues(key='url', value='localhost'),
    CredentialValues(key='port', value='5432'),
    CredentialValues(key='database_name', value='mydb'),
    CredentialValues(key='username', value='user'),
    CredentialValues(key='password', value='pass'),
]


def test_healthcheck_sql_driver_text_is_redacted_on_settings_path():
    request = TestSettingRequest(credential_type=CredentialTypes.SQL, credential_values=_SQL_REQUEST_VALUES)
    raw = ConnectionError(
        'Cannot connect to database: FATAL postgresql://admin:s3cret@10.0.0.5:5432/mydb authentication failed'
    )

    with patch.object(SQLTool, '_healthcheck', side_effect=raw):
        ok, message = SettingsTester(request)._test_sql()

    assert ok is False
    assert message == (
        'Cannot connect to database: FATAL postgresql://***:***@[IP_ADDRESS]:5432/mydb authentication failed'
    )
    assert 's3cret' not in message
    assert '10.0.0.5' not in message


def test_healthcheck_servicenow_response_body_secrets_are_redacted_on_settings_path():
    request = TestSettingRequest(
        credential_type=CredentialTypes.SERVICENOW,
        credential_values=[
            CredentialValues(key='url', value='https://snow.example.com'),
            CredentialValues(key='api_key', value='key'),
        ],
    )
    body = '{"error": {"message": "Invalid"}, "password": "hunter2", "token": "tok123"}'
    raw = ToolException(f'ServiceNow tool exception. Status: 401. Response: {body}')

    with patch.object(ServiceNowTableTool, '_healthcheck', side_effect=raw):
        ok, message = SettingsTester(request)._test_snow()

    assert ok is False
    assert message == (
        'ServiceNow tool exception. Status: 401. Response: '
        '{"error": {"message": "Invalid"}, "password": "***", "token": "***"}'
    )
    assert 'hunter2' not in message
    assert 'tok123' not in message


def test_healthcheck_jira_handler_message_is_kept_unchanged():
    request = TestSettingRequest(
        credential_type=CredentialTypes.JIRA,
        credential_values=[CredentialValues(key='url', value='test'), CredentialValues(key='token', value='test')],
    )

    with patch.object(GenericJiraIssueTool, '_healthcheck', side_effect=AssertionError(JIRA_ERROR_MSG)):
        assert SettingsTester(request)._test_jira() == (False, JIRA_ERROR_MSG)
