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

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from threading import Lock
from typing import TYPE_CHECKING

from cachetools import TTLCache

from codemie.configs import config, logger
from codemie.enterprise.litellm.model_assignments import clear_user_model_caches

if TYPE_CHECKING:
    from codemie.rest_api.models.settings import LiteLLMCredentials, Settings


@dataclass(frozen=True)
class ResolvedLiteLLMUserCredentials:
    credentials: LiteLLMCredentials
    setting_id: str
    alias: str | None = None
    is_personal: bool = True


class IntegrationHeaderRejection(StrEnum):
    NOT_FOUND = "not_found"
    NOT_USER_SCOPE = "not_user_scope"
    NOT_OWNED = "not_owned"
    PROJECT_MISMATCH = "project_mismatch"
    DECRYPT_FAILED = "decrypt_failed"
    EMPTY_KEY = "empty_key"


class IntegrationHeaderError(Exception):
    def __init__(self, rejection: IntegrationHeaderRejection, integration_project: str | None = None):
        super().__init__(rejection.value)
        self.rejection = rejection
        self.integration_project = integration_project


_NO_USER_CREDENTIALS = object()
_MAX_INTEGRATION_ID_LENGTH = 200
_user_credentials_cache: TTLCache = TTLCache(maxsize=4096, ttl=config.LITELLM_USER_CREDENTIALS_CACHE_TTL)
_integration_credentials_cache: TTLCache = TTLCache(maxsize=4096, ttl=config.LITELLM_USER_CREDENTIALS_CACHE_TTL)
_integration_credentials_cache_lock = Lock()


def _build_cache_key(
    user_id: str,
    project_name: str | None,
    llm_model: str | None = None,
) -> tuple[str, str, str]:
    return user_id, project_name or "", llm_model or ""


def clear_litellm_user_credentials_cache(user_id: str | None = None) -> None:
    """Clear cached LiteLLM credentials, model listings and key assignments for one user, or for all users."""
    clear_user_model_caches(user_id)
    _clear_integration_credentials_cache(user_id)
    if user_id is None:
        _user_credentials_cache.clear()
        return
    keys_to_delete = [key for key in _user_credentials_cache if key[0] == user_id]
    for key in keys_to_delete:
        _user_credentials_cache.pop(key, None)


def _clear_integration_credentials_cache(user_id: str | None) -> None:
    with _integration_credentials_cache_lock:
        for key in list(_integration_credentials_cache):
            if user_id is None or key[0] == user_id:
                _integration_credentials_cache.pop(key, None)


def resolve_litellm_user_credentials(
    *,
    user_id: str,
    username: str,
    project_name: str | None = None,
    llm_model: str | None = None,
) -> ResolvedLiteLLMUserCredentials | None:
    if not user_id:
        return None

    cache_key = _build_cache_key(user_id, project_name, llm_model)
    if cache_key in _user_credentials_cache:
        cached = _user_credentials_cache[cache_key]
        result = None if cached is _NO_USER_CREDENTIALS else cached
        logger.info(
            f"credential_event=user_litellm_credentials_cache_hit username={username!r} "
            f"user_id={user_id!r} project_name={project_name!r} model={llm_model!r} "
            f"resolved={result is not None} "
            f"is_personal={(result.is_personal if result is not None else None)!r} "
            f"alias={(result.alias if result is not None else None)!r}"
        )
        return result

    try:
        resolved = _resolve_litellm_user_credentials_uncached(
            user_id=user_id,
            username=username,
            project_name=project_name,
            llm_model=llm_model,
        )
    except Exception as exc:
        logger.error(
            f"credential_event=user_litellm_credentials_resolution_failed "
            f"username={username!r} user_id={user_id!r} project_name={project_name!r} "
            f"exception_type={type(exc).__name__}"
        )
        resolved = None

    _user_credentials_cache[cache_key] = resolved if resolved is not None else _NO_USER_CREDENTIALS
    logger.info(
        f"credential_event=user_litellm_credentials_resolved username={username!r} "
        f"user_id={user_id!r} project_name={project_name!r} model={llm_model!r} "
        f"resolved={resolved is not None} "
        f"is_personal={(resolved.is_personal if resolved is not None else None)!r} "
        f"alias={(resolved.alias if resolved is not None else None)!r}"
    )
    return resolved


def _resolve_litellm_user_credentials_uncached(
    *,
    user_id: str,
    username: str,
    project_name: str | None,
    llm_model: str | None = None,
) -> ResolvedLiteLLMUserCredentials | None:
    from codemie.rest_api.models.settings import SettingType
    from codemie.service.settings.base_settings import SearchFields
    from codemie.service.settings.settings import SettingsService
    from codemie_tools.base.models import CredentialTypes

    credentials = SettingsService.get_litellm_creds(project_name=project_name, user_id=user_id)
    if credentials and credentials.api_key:
        setting = SettingsService.retrieve_setting(
            {
                SearchFields.CREDENTIAL_TYPE: CredentialTypes.LITE_LLM,
                SearchFields.PROJECT_NAME: project_name,
                SearchFields.USER_ID: user_id,
            }
        )
        # A project-scoped key (e.g. platform budget key) must never qualify as a personal user
        # credential — returning it would incorrectly activate user_credentials_bypass mode.
        if getattr(setting, "setting_type", None) != SettingType.PROJECT.value:
            return _build_resolved(setting, credentials)
        logger.info(
            f"credential_event=skipped_project_scoped_setting username={username!r} "
            f"user_id={user_id!r} project_name={project_name!r} "
            f"alias={getattr(setting, 'alias', None)!r}"
        )
    else:
        logger.info(
            f"credential_event=no_user_litellm_credentials username={username!r} "
            f"user_id={user_id!r} project_name={project_name!r}"
        )

    # No personal key found — fall back to project premium key for premium models.
    if project_name and llm_model:
        return _try_resolve_premium_credentials(project_name, llm_model)

    return None


def resolve_integration_credentials(
    integration_id: str, *, user_id: str, project_name: str | None
) -> ResolvedLiteLLMUserCredentials:
    setting = _load_integration(integration_id)
    rejection = _integration_header_rejection(
        setting, integration_id=integration_id, user_id=user_id, project_name=project_name
    )
    if rejection is not None:
        is_mismatch = rejection is IntegrationHeaderRejection.PROJECT_MISMATCH
        raise IntegrationHeaderError(rejection, setting.project_name if is_mismatch else None)

    stored_key = setting.credential("api_key")
    cache_key = (user_id, integration_id, stored_key)
    with _integration_credentials_cache_lock:
        cached = _integration_credentials_cache.get(cache_key)
    if cached is not None:
        return cached

    resolved = _read_integration_credentials(setting)
    was_decrypted = resolved.credentials.api_key != stored_key
    if was_decrypted:
        with _integration_credentials_cache_lock:
            _integration_credentials_cache[cache_key] = resolved
    return resolved


def _load_integration(integration_id: str) -> Settings | None:
    from codemie.rest_api.models.settings import Settings

    if len(integration_id) > _MAX_INTEGRATION_ID_LENGTH:
        return None
    return Settings.find_by_id(integration_id)


def _integration_header_rejection(
    setting: Settings | None, *, integration_id: str, user_id: str, project_name: str | None
) -> IntegrationHeaderRejection | None:
    from codemie.rest_api.models.settings import SettingType
    from codemie.rest_api.security.user import same_project_name
    from codemie_tools.base.models import CredentialTypes

    if setting is None or setting.id != integration_id or setting.credential_type != CredentialTypes.LITE_LLM:
        return IntegrationHeaderRejection.NOT_FOUND
    if setting.setting_type != SettingType.USER.value:
        return IntegrationHeaderRejection.NOT_USER_SCOPE
    if setting.user_id != user_id:
        return IntegrationHeaderRejection.NOT_OWNED
    in_project = (
        project_name is None
        or setting.project_name == project_name
        or same_project_name(setting.project_name, project_name)
    )
    if not (setting.is_global or in_project):
        return IntegrationHeaderRejection.PROJECT_MISMATCH
    return None


def _read_integration_credentials(setting: Settings) -> ResolvedLiteLLMUserCredentials:
    from codemie.rest_api.models.settings import LiteLLMCredentials
    from codemie.service.settings.settings import SettingsService

    try:
        setting.credential_values = SettingsService._decrypt_fields(setting.credential_values)
    except Exception:
        raise IntegrationHeaderError(IntegrationHeaderRejection.DECRYPT_FAILED) from None

    credentials = SettingsService._build_credential_result(setting, SettingsService.LITELLM_FIELDS, LiteLLMCredentials)
    if not credentials or not credentials.api_key:
        raise IntegrationHeaderError(IntegrationHeaderRejection.EMPTY_KEY)
    return _build_resolved(setting, credentials)


def _try_resolve_premium_credentials(
    project_name: str,
    llm_model: str,
) -> ResolvedLiteLLMUserCredentials | None:
    from codemie.enterprise.litellm.budget_categories import BudgetCategory
    from codemie.enterprise.litellm.dependencies import is_premium_model
    from codemie.service.settings.base_settings import SearchFields
    from codemie.service.settings.settings import SettingsService
    from codemie_tools.base.models import CredentialTypes

    if not is_premium_model(llm_model):
        return None
    premium_alias = f"codemie:project:{project_name}:category:{BudgetCategory.PREMIUM_MODELS.value}"
    premium_setting = SettingsService.retrieve_setting(
        {
            SearchFields.ALIAS: premium_alias,
            SearchFields.PROJECT_NAME: project_name,
            SearchFields.CREDENTIAL_TYPE: CredentialTypes.LITE_LLM,
        }
    )
    if not premium_setting:
        return None
    premium_credentials = SettingsService.get_project_litellm_creds_by_alias(project_name, premium_alias)
    if premium_credentials and premium_credentials.api_key:
        return _build_resolved(premium_setting, premium_credentials, is_personal=False)
    return None


def _build_resolved(
    setting: object, credentials: LiteLLMCredentials, *, is_personal: bool = True
) -> ResolvedLiteLLMUserCredentials:
    return ResolvedLiteLLMUserCredentials(
        credentials=credentials,
        setting_id=getattr(setting, "id", ""),
        alias=getattr(setting, "alias", None),
        is_personal=is_personal,
    )


def get_personal_litellm_credentials(
    user_id: str,
    user_applications: list[str] | None = None,
    project_name: str | None = None,
) -> LiteLLMCredentials | None:
    """
    Get the user's personal LiteLLM credentials, for model listing.

    Uses the same resolution as the proxy runtime (resolve_litellm_user_credentials), so a
    project-scoped key (SettingType.PROJECT) is never taken as the user's own key. When
    `project_name` is given, only that project (and global user keys) is checked; otherwise
    global user keys are checked first, followed by the user's `user_applications` projects.
    Returns None when the user has no personal key, in which case callers keep the
    account-level model list.
    """
    if project_name is not None:
        resolved = resolve_litellm_user_credentials(user_id=user_id, username=user_id, project_name=project_name)
        return resolved.credentials if resolved is not None and resolved.is_personal else None

    for candidate_project in (None, *(user_applications or ())):
        resolved = resolve_litellm_user_credentials(user_id=user_id, username=user_id, project_name=candidate_project)
        if resolved is not None and resolved.is_personal:
            return resolved.credentials
    return None


def get_litellm_credentials_for_user(user_id: str, user_applications: list[str]) -> LiteLLMCredentials | None:
    """
    Get LiteLLM credentials for user from core SettingsService.

    This compatibility helper keeps the legacy lookup behavior used by callers
    outside the proxy runtime. The proxy runtime uses
    resolve_litellm_user_credentials() so project credentials are not selected
    by request headers.
    """
    from codemie.core.exceptions import ExtendedHTTPException
    from codemie.service.settings.settings import SettingsService

    try:
        creds = SettingsService.get_litellm_creds(project_name=None, user_id=user_id)
        if creds:
            logger.debug(f"Found user-level LiteLLM credentials for {user_id}")
            return creds
    except (ExtendedHTTPException, ValueError, KeyError) as e:
        logger.debug(f"No user-level LiteLLM credentials for {user_id}: {e}")
    except Exception as e:
        logger.warning(f"Unexpected error retrieving user-level LiteLLM credentials for {user_id}: {e}")

    if user_applications:
        for app in user_applications:
            try:
                creds = SettingsService.get_litellm_creds(project_name=app, user_id=user_id)
                if creds:
                    logger.debug(f"Found app-level LiteLLM credentials for {user_id} in {app}")
                    return creds
            except (ExtendedHTTPException, ValueError, KeyError) as e:
                logger.debug(f"No LiteLLM credentials for {user_id} in {app}: {e}")
                continue
            except Exception as e:
                logger.warning(f"Unexpected error retrieving LiteLLM credentials for {user_id} in {app}: {e}")
                continue

    return None
