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

"""`IntegrationResolver`, no-secret step (AC7, AC8, AC3): a stored row gives its core Api or a named refusal.

Rows are detached in-memory settings whose sensitive values are opaque ciphertext; any decryption fails the test. The
user is the snapshot's loaded user, so `Ability` READ runs in memory (a named grant would read the database and fails).
"""

from __future__ import annotations

import pytest

from codemie.configs import config
from codemie.configs.customer_config import customer_config
from codemie.core.ability import Ability
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.security.user import User
from codemie.service.encryption.encryption_factory import EncryptionFactory
from codemie.service.integration_credentials.resolver import IntegrationResolver, ResolvedIntegration
from codemie.service.integration_gateway.callers import Principal
from codemie.service.settings.settings import SettingsService
from codemie_integrations.apis import GitHubApi, GitLabApi, JiraApi
from codemie_integrations.values import ConsentRequired, CredentialFacts, Origin, Refusal
from codemie_tools.base.models import CredentialTypes

CIPHERTEXT = "ciphertext-never-decrypted"
PRINCIPAL = Principal("u1", "p1")
USER = User(id="u1", username="u1", project_names=["p1"])


@pytest.fixture(autouse=True)
def no_decryption(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("the no-secret step decrypted a value")

    monkeypatch.setattr(EncryptionFactory, "get_current_encryption_service", refuse)
    monkeypatch.setattr(SettingsService, "_decrypt_fields", refuse)


@pytest.fixture(autouse=True)
def in_memory_access(monkeypatch):
    def no_database(*_args, **_kwargs):
        raise AssertionError("Ability READ read the database")

    monkeypatch.setattr(Ability, "granted", no_database)
    # ENV=local makes every user an admin; user management mode takes `is_admin` as given (False).
    monkeypatch.setattr(config, "ENV", "dev")
    monkeypatch.setattr(customer_config, "tool_defaults", {})


class FakeTokens:
    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    def access_token(self, *, provider: str, integration_id: str, user_id: str) -> str | ConsentRequired:
        self.calls.append({"provider": provider, "integration_id": integration_id, "user_id": user_id})
        return ConsentRequired(provider, integration_id)


def _row(
    ctype: CredentialTypes,
    values: dict[str, object],
    *,
    setting_id: str = "s1",
    setting_type: SettingType = SettingType.USER,
    user_id: str = "u1",
    project: str = "p1",
) -> Settings:
    return Settings(
        id=setting_id,
        user_id=user_id,
        project_name=project,
        setting_type=setting_type,
        credential_type=ctype,
        credential_values=[CredentialValues(key=key, value=value) for key, value in values.items()],
    )


def _resolve(row: Settings, *, user: User | None = USER, principal: Principal = PRINCIPAL):
    return IntegrationResolver().resolve(row.id, {row.id: row}, principal, user)


def _api(row: Settings, api_class: type):
    resolved = _resolve(row)
    assert isinstance(resolved, ResolvedIntegration), resolved
    assert resolved.setting_id == row.id
    assert isinstance(resolved.api, api_class)
    return resolved.api


def _credential(api, path: str, tokens: FakeTokens | None = None):
    return api.credential(CredentialFacts(method="GET", path=path), tokens or FakeTokens())


# --- one test per stored type ---------------------------------------------------------------------------------------


def test_gitlab_pat_row_gives_gitlab_api_with_the_marker_and_token_name() -> None:
    row = _row(CredentialTypes.GIT, {"url": "https://gitlab.example.com/gl", "token": CIPHERTEXT, "name": "deploy"})

    api = _api(row, GitLabApi)

    assert api.upstream().primary == Origin("https", "gitlab.example.com")
    assert api.upstream().base_path == "/gl"
    assert _credential(api, "/gl/api/v4/projects") == Refusal("token is a no-secret marker")
    assert api._token_name == "deploy"  # the git username source travels to the Api, not through the config


def test_gitlab_oauth_row_gives_gitlab_api_reading_the_snapshot_users_token() -> None:
    row = _row(CredentialTypes.GIT, {"url": "https://gitlab.example.com", "auth_type": "oauth"})
    tokens = FakeTokens()

    api = _api(row, GitLabApi)

    assert api.upstream().primary == Origin("https", "gitlab.example.com")
    assert isinstance(_credential(api, "/api/v4/projects", tokens), ConsentRequired)
    assert tokens.calls == [{"provider": "gitlab", "integration_id": "s1", "user_id": "u1"}]


def test_github_pat_row_gives_github_api_with_the_marker() -> None:
    row = _row(
        CredentialTypes.GIT,
        {"url": "https://github.com", "token": CIPHERTEXT, "provider": "github", "name": "bot"},
    )

    api = _api(row, GitHubApi)

    assert api.upstream().primary == Origin("https", "github.com")
    assert not api.github_app
    assert _credential(api, "/org/repo.git/info/refs") == Refusal("token is a no-secret marker")
    assert api._token_name == "bot"


def test_github_app_row_gives_github_api_refused_by_credential() -> None:
    row = _row(
        CredentialTypes.GIT,
        {"url": "https://github.com", "auth_type": "github_app", "app_id": "42", "private_key": CIPHERTEXT},
    )

    api = _api(row, GitHubApi)

    assert api.github_app
    assert _credential(api, "/org/repo.git/info/refs") == Refusal("github_app")


def test_jira_server_row_gives_bearer_jira_api_with_the_marker() -> None:
    row = _row(CredentialTypes.JIRA, {"url": "https://jira.example.com", "token": CIPHERTEXT})

    api = _api(row, JiraApi)

    assert not api.cloud
    assert _credential(api, "/rest/api/2/issue/X-1") == Refusal("token is a no-secret marker")


def test_jira_cloud_row_gives_cloud_jira_api_with_the_marker() -> None:
    row = _row(
        CredentialTypes.JIRA,
        {"url": "https://x.atlassian.net", "token": CIPHERTEXT, "username": "me@example.com", "is_cloud": True},
    )

    api = _api(row, JiraApi)

    assert api.cloud
    assert _credential(api, "/rest/api/2/issue/X-1") == Refusal("token is a no-secret marker")


def test_jira_cloud_row_without_username_is_refused_by_credential() -> None:
    row = _row(CredentialTypes.JIRA, {"url": "https://x.atlassian.net", "token": CIPHERTEXT, "is_cloud": "true"})

    api = _api(row, JiraApi)

    assert _credential(api, "/rest/api/2/issue/X-1") == Refusal("jira cloud username is missing")


def test_jira_password_alias_becomes_the_marker() -> None:
    row = _row(CredentialTypes.JIRA, {"url": "https://jira.example.com", "password": CIPHERTEXT})

    api = _api(row, JiraApi)

    assert _credential(api, "/rest/api/2/issue/X-1") == Refusal("token is a no-secret marker")


# --- class choice ----------------------------------------------------------------------------------------------------


def test_github_oauth_row_is_refused_at_the_class_choice() -> None:
    row = _row(CredentialTypes.GIT, {"url": "https://github.com", "provider": "github", "auth_type": "oauth"})

    assert _resolve(row) == Refusal("git github oauth setting is not a supported integration")


@pytest.mark.parametrize("ctype", [CredentialTypes.CONFLUENCE, CredentialTypes.AWS])
def test_other_credential_types_are_not_served(ctype: CredentialTypes) -> None:
    row = _row(ctype, {"url": "https://example.com", "token": CIPHERTEXT})

    assert _resolve(row) == Refusal("credential type is not a supported integration")


@pytest.mark.parametrize("ctype", [CredentialTypes.GIT, CredentialTypes.JIRA])
def test_row_with_no_stored_values_is_refused_without_raising(ctype: CredentialTypes) -> None:
    """A legacy row whose value list is NULL: refused like a row without a url, never an exception."""
    row = _row(ctype, {"url": "https://gitlab.example.com"})
    row.credential_values = None

    assert _resolve(row) == Refusal("missing or empty url")


@pytest.mark.parametrize("url", [5, None, " "])
def test_git_row_whose_url_is_not_text_is_refused_without_raising(url) -> None:
    row = _row(CredentialTypes.GIT, {"token": CIPHERTEXT})
    row.credential_values = [*row.credential_values, CredentialValues.model_construct(key="url", value=url)]

    assert _resolve(row) == Refusal("missing or empty url")


def test_git_row_of_an_unknown_provider_is_not_served() -> None:
    row = _row(CredentialTypes.GIT, {"url": "https://bitbucket.example.com", "token": CIPHERTEXT})

    assert _resolve(row) == Refusal("git setting is not a supported git provider")


def test_url_rules_come_from_the_registry() -> None:
    row = _row(CredentialTypes.GIT, {"url": "https://acme.ghe.com", "token": CIPHERTEXT, "provider": "github"})

    api = _api(row, GitHubApi)

    # The registry's rule (``github_api_origin``) gives a ``*.ghe.com`` host its ``api.`` origin.
    assert api.upstream().primary == Origin("https", "acme.ghe.com")
    assert [extra.origin for extra in api.upstream().extras] == [Origin("https", "api.acme.ghe.com")]


def test_row_that_builds_no_valid_config_is_refused_without_its_values() -> None:
    row = _row(CredentialTypes.GIT, {"url": "https://github.com", "provider": "github"})

    refusal = _resolve(row)

    assert refusal == Refusal("setting does not build a valid config")


# --- stale ids and access ------------------------------------------------------------------------------------------


def test_deleted_id_is_refused_and_never_yields_another_setting() -> None:
    other = _row(CredentialTypes.GIT, {"url": "https://gitlab.example.com", "token": CIPHERTEXT}, setting_id="s2")

    refused = IntegrationResolver().resolve("s1", {"s2": other}, PRINCIPAL, USER)

    assert refused == Refusal("setting not found")


def test_retyped_id_is_refused_with_the_internal_cause() -> None:
    retyped = _row(CredentialTypes.CONFLUENCE, {"url": "https://confluence.example.com", "token": CIPHERTEXT})

    assert _resolve(retyped) == Refusal("credential type is not a supported integration")


def test_project_setting_of_another_project_is_out_of_scope() -> None:
    row = _row(
        CredentialTypes.JIRA,
        {"url": "https://jira.example.com", "token": CIPHERTEXT},
        setting_type=SettingType.PROJECT,
        project="other",
    )

    assert _resolve(row) == Refusal("setting access refused: out_of_scope")


def test_user_setting_of_another_user_is_out_of_scope() -> None:
    row = _row(CredentialTypes.JIRA, {"url": "https://jira.example.com", "token": CIPHERTEXT}, user_id="u2")

    assert _resolve(row) == Refusal("setting access refused: out_of_scope")


def test_missing_snapshot_user_is_refused() -> None:
    row = _row(CredentialTypes.JIRA, {"url": "https://jira.example.com", "token": CIPHERTEXT})

    assert _resolve(row, user=None) == Refusal("setting access refused: no_user")


def test_project_setting_without_read_access_is_refused() -> None:
    row = _row(
        CredentialTypes.JIRA,
        {"url": "https://jira.example.com", "token": CIPHERTEXT},
        setting_type=SettingType.PROJECT,
        user_id="u9",  # its creator would keep READ
    )
    outsider = User(id="u1", username="u1", project_names=["elsewhere"])

    assert _resolve(row, user=outsider) == Refusal("setting access refused: no_access")


def test_resolve_row_skips_the_access_check() -> None:
    row = _row(CredentialTypes.JIRA, {"url": "https://jira.example.com", "token": CIPHERTEXT}, user_id="u2")

    resolved = IntegrationResolver().resolve_row("s1", row)

    assert isinstance(resolved, ResolvedIntegration)
    assert isinstance(resolved.api, JiraApi)
    assert IntegrationResolver().resolve_row("s1", None) == Refusal("setting not found")


# --- customer defaults (AC3) -----------------------------------------------------------------------------------------


def test_jira_url_customer_default_reaches_the_api(monkeypatch) -> None:
    monkeypatch.setattr(customer_config, "tool_defaults", {"jira": {"url": "https://jira.customer.example/j"}})
    row = _row(CredentialTypes.JIRA, {"token": CIPHERTEXT})

    api = _api(row, JiraApi)

    assert api.upstream().primary == Origin("https", "jira.customer.example")
    assert api.upstream().base_path == "/j"


def test_jira_cloud_customer_default_reaches_the_api(monkeypatch) -> None:
    monkeypatch.setattr(customer_config, "tool_defaults", {"jira": {"cloud": True}})
    row = _row(CredentialTypes.JIRA, {"url": "https://x.atlassian.net", "token": CIPHERTEXT, "username": "me"})

    api = _api(row, JiraApi)

    assert api.cloud


# --- credential step: the decrypted Api (Task 11) --------------------------------------------------------------------


def _decrypting(seen: list[str]):
    def decrypt(value: str) -> str:
        seen.append(value)
        return value.removeprefix("enc:")

    return decrypt


def test_resolve_row_decrypted_builds_the_api_from_decrypted_stored_values() -> None:
    row = _row(CredentialTypes.GIT, {"url": "https://gitlab.example.com", "token": "enc:the-pat", "name": "deploy"})
    seen: list[str] = []

    resolved = IntegrationResolver().resolve_row_decrypted("s1", row, _decrypting(seen), "u1")

    assert isinstance(resolved, ResolvedIntegration)
    assert isinstance(resolved.api, GitLabApi)
    plan = _credential(resolved.api, "/api/v4/projects")
    assert plan.header("Authorization") == "Bearer the-pat"
    assert seen == ["enc:the-pat"]  # only the stored-encrypted value; url and name are plain
    assert row.credential("token") == "enc:the-pat"  # the loaded row is never changed


def test_resolve_row_decrypted_skips_empty_sensitive_values() -> None:
    row = _row(CredentialTypes.GIT, {"url": "https://gitlab.example.com", "auth_type": "oauth", "token": ""})
    seen: list[str] = []

    resolved = IntegrationResolver().resolve_row_decrypted("s1", row, _decrypting(seen), "u1")

    assert isinstance(resolved, ResolvedIntegration)
    assert seen == []


def test_resolve_row_decrypted_raises_when_a_value_does_not_decrypt() -> None:
    row = _row(CredentialTypes.JIRA, {"url": "https://jira.example.com", "token": "enc:x"})

    def broken(_value: str) -> str:
        raise ValueError("cannot decrypt")

    with pytest.raises(ValueError, match="cannot decrypt"):
        IntegrationResolver().resolve_row_decrypted("s1", row, broken)


def test_resolve_row_decrypted_refuses_like_the_no_secret_step() -> None:
    seen: list[str] = []
    other = _row(CredentialTypes.CONFLUENCE, {"url": "https://c.example.com", "token": "enc:x"})

    assert IntegrationResolver().resolve_row_decrypted("s1", None, _decrypting(seen)) == Refusal("setting not found")
    assert IntegrationResolver().resolve_row_decrypted("s1", other, _decrypting(seen)) == Refusal(
        "credential type is not a supported integration"
    )
    assert seen == []
