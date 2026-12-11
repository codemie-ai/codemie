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

"""`IntegrationResolver`, no-secret step: a loaded setting row → its core `IntegrationApi`, or a core `Refusal`.

It works on rows already read (the gateway's one `caller_snapshot_by_actor` read) and decrypts nothing:

1. the config class from the row: JIRA gives `JiraConfig`; GIT goes through `git_provider` to `GitlabConfig` or
   `GithubConfig`; any other type is not served, and a GitHub OAuth row is refused here;
2. the project match and `Ability` READ on the snapshot user (`setting_access_cause`, no reads);
3. the config through `build_config` (customer defaults included) from the row's plain values, with
   `NO_SECRET_MARKER` in each sensitive value the row holds, so the PAT/App presence checks pass unrelaxed;
4. the Api from the core registry, which owns the URL and host rules.

The git username source (the PAT's stored `name`) is not a config field; it reaches the git Apis as the registry
option `token_name`. A refusal reason is a fixed phrase or a cause code: never a URL, a value or a secret. There is
no chain entrance: a setting is resolved by its id only.

The credential step (`resolve_row_decrypted`) runs only inside the gateway release, on the releaser's pool: the same
row and class choice, with each stored-encrypted value decrypted into the config kwargs (the row is never changed).
A value that does not decrypt raises; the releaser compares the result with the no-secret Api before `credential()`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from codemie.core.models import CodeRepoType
from codemie.rest_api.models.settings import Settings
from codemie.rest_api.security.user import User
from codemie.service.integration_credentials.setting_access import setting_access_cause
from codemie.service.integration_gateway.callers import Principal
from codemie.service.oauth.folded_credentials import AUTH_TYPE_KEY, OAUTH_AUTH_TYPE
from codemie.service.settings.config_builder import build_config
from codemie.service.settings.git_provider import git_provider
from codemie.service.settings.settings import SettingsService
from codemie_integrations.api import IntegrationApi
from codemie_integrations.config import CodeMieToolConfig, CredentialTypes, GithubConfig, GitlabConfig, JiraConfig
from codemie_integrations.registry import api_for
from codemie_integrations.values import NO_SECRET_MARKER, Refusal

_GIT_CONFIG: Final[Mapping[CodeRepoType, type[CodeMieToolConfig]]] = {
    CodeRepoType.GITLAB: GitlabConfig,
    CodeRepoType.GITHUB: GithubConfig,
}
_GIT_CONFIGS: Final = frozenset(_GIT_CONFIG.values())
_TOKEN_NAME_KEY: Final = "name"
# Values stored encrypted (`SettingsService.LIST_OF_SENSITIVE_FIELDS`, e.g. Jira's `password` alias of `token`):
# never passed through as plain values, whether or not the config class marks the field sensitive.
_STORED_ENCRYPTED: Final = frozenset(SettingsService.LIST_OF_SENSITIVE_FIELDS)

NOT_FOUND: Final = Refusal("setting not found")
NO_URL: Final = Refusal("missing or empty url")


@dataclass(frozen=True)
class ResolvedIntegration:
    """A setting the caller may use, as its core Api (built without secrets)."""

    setting_id: str
    api: IntegrationApi


def config_class_of(row: Settings) -> type[CodeMieToolConfig] | Refusal:  # noqa: PLR0911  # one early return per distinct outcome
    """The config class a stored row builds, or why it is not an integration the core serves. Reads nothing.

    A row with no stored values (a legacy NULL list), or a GIT row whose url is not text, is refused, never raised on.
    """
    if not row.credential_values:
        return NO_URL
    if row.credential_type == CredentialTypes.JIRA:
        return JiraConfig
    if row.credential_type != CredentialTypes.GIT:
        return Refusal("credential type is not a supported integration")
    url = _credential(row, "url")
    if not isinstance(url, str) or not url.strip():
        return NO_URL  # the provider rule reads the url as text
    try:
        config_class = _GIT_CONFIG.get(git_provider(row))
    except ValueError:
        return Refusal("url cannot be parsed")
    if config_class is None:
        return Refusal("git setting is not a supported git provider")
    if config_class is GithubConfig and _credential(row, AUTH_TYPE_KEY) == OAUTH_AUTH_TYPE:
        return Refusal("git github oauth setting is not a supported integration")
    return config_class


class IntegrationResolver:
    """The no-secret step. `resolve` checks access on the snapshot user; `resolve_row` is for a caller that has."""

    def resolve(
        self, setting_id: str, rows: Mapping[str, Settings], principal: Principal, user: User | None
    ) -> ResolvedIntegration | Refusal:
        """`setting_id` from the rows of one read, for `principal` and its loaded `user`. In memory."""
        row = rows.get(setting_id)
        if row is None or row.id != setting_id:
            return NOT_FOUND
        config_class = config_class_of(row)
        if isinstance(config_class, Refusal):
            return config_class
        cause = setting_access_cause(None, row, principal, user)
        if cause is not None:
            return Refusal(f"setting access refused: {cause}")
        return _resolved(setting_id, row, config_class, _no_secret_values(row, config_class, principal.user_id))

    def resolve_row(
        self, setting_id: str, row: Settings | None, acting_user_id: str = ""
    ) -> ResolvedIntegration | Refusal:
        """The row's Api without the access check: for a caller that decided access on the same read."""
        if row is None or row.id != setting_id:
            return NOT_FOUND
        config_class = config_class_of(row)
        if isinstance(config_class, Refusal):
            return config_class
        return _resolved(setting_id, row, config_class, _no_secret_values(row, config_class, acting_user_id))

    def resolve_row_decrypted(
        self, setting_id: str, row: Settings | None, decrypt: Callable[[str], str], acting_user_id: str = ""
    ) -> ResolvedIntegration | Refusal:
        """The credential step's build: the row's Api with its stored-encrypted values decrypted. No access check.

        Blocking (`decrypt`); a value that does not decrypt raises. Each sensitive value lives only in the config.
        """
        if row is None or row.id != setting_id:
            return NOT_FOUND
        config_class = config_class_of(row)
        if isinstance(config_class, Refusal):
            return config_class
        return _resolved(setting_id, row, config_class, _decrypted_values(row, config_class, decrypt, acting_user_id))


def _resolved(
    setting_id: str, row: Settings, config_class: type[CodeMieToolConfig], values: dict[str, Any]
) -> ResolvedIntegration | Refusal:
    try:
        config = build_config(config_class, values)
    except (ValueError, TypeError):
        # The validation message quotes input values: only the fixed phrase leaves.
        return Refusal("setting does not build a valid config")
    options: dict[str, Any] = {}
    if config_class in _GIT_CONFIGS:
        token_name = _credential(row, _TOKEN_NAME_KEY)
        options["token_name"] = token_name if isinstance(token_name, str) and token_name else None
    api = api_for(config, **options)
    if isinstance(api, Refusal):
        return api
    return ResolvedIntegration(setting_id, api)


def _no_secret_values(row: Settings, config_class: type[CodeMieToolConfig], acting_user_id: str) -> dict[str, Any]:
    """The row's config kwargs (OAuth fields injected as `get_config` does), each held secret replaced by the marker.

    An empty sensitive value is dropped: the row does not hold that secret.
    """
    values = SettingsService._inject_oauth_config_values(row, user_id=acting_user_id)
    secret_keys = _sensitive_fields(config_class) | _STORED_ENCRYPTED
    plain: dict[str, Any] = {}
    for key, value in values.items():
        if key not in secret_keys:
            plain[key] = value
        elif value not in (None, ""):
            plain[key] = NO_SECRET_MARKER
    return plain


def _decrypted_values(
    row: Settings, config_class: type[CodeMieToolConfig], decrypt: Callable[[str], str], acting_user_id: str
) -> dict[str, Any]:
    """The row's config kwargs with each stored-encrypted value decrypted, as `get_config` reads them.

    An empty sensitive value is dropped, as in the no-secret step, so both builds see the same keys.
    """
    values = SettingsService._inject_oauth_config_values(row, user_id=acting_user_id)
    secret_keys = _sensitive_fields(config_class) | _STORED_ENCRYPTED
    decrypted: dict[str, Any] = {}
    for key, value in values.items():
        if key not in secret_keys:
            decrypted[key] = value
        elif value not in (None, ""):
            decrypted[key] = decrypt(value) if key in _STORED_ENCRYPTED else value
    return decrypted


def _sensitive_fields(config_class: type[CodeMieToolConfig]) -> frozenset[str]:
    """The fields the config marks `sensitive` in their JSON schema extra."""
    return frozenset(
        name
        for name, info in config_class.model_fields.items()
        if isinstance(info.json_schema_extra, dict) and info.json_schema_extra.get("sensitive")
    )


def _credential(row: Settings, key: str) -> Any:
    return row.credential(key) if row.credential_values else None
