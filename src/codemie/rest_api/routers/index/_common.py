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

import base64
import json
from typing import Optional

from elasticsearch.exceptions import NotFoundError
from fastapi import status

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import (
    Application,
)
from codemie.datasource.exceptions import ConnectionException
from codemie.datasource.loader.git_loader import GitBatchLoader
from codemie.rest_api.models.index import (
    IndexInfo,
    KnowledgeBaseIndexInfo,
)
from codemie.rest_api.security.user import User
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.settings.settings import SettingsService


# Error message constants
CHECK_PERMISSIONS_MESSAGE = "Please check your user permissions or contact an administrator for assistance."
ACCESS_DENIED_MESSAGE = "Access denied"


INDEX_NOT_FOUND_MESSAGE = "Index not found"
INDEX_NOT_FOUND_HELP = (
    "Please verify the index name and project name. If you believe this index should exist, "
    "check your project configuration or contact support."
)
APPLICATION_NOT_FOUND_MESSAGE = "Application not found"
APPLICATION_NOT_FOUND_HELP = (
    "Please verify the application name and ensure it exists. If you believe this is an error, contact support."
)
INVALID_INPUT_PARAMETERS_HELP = "Ensure that the submitted parameters are correct"
INCORRECT_DATASOURCE_SETUP_MESSAGE = "Datasource setup is incorrect"
EDIT_SUCCESSFUL = "Edit successful"
SHAREPOINT_FETCH_RESTARTED = "Saved. Fetching restarted with the updated details."


# Project change related constants
INDEX_EXISTS_MESSAGE = "Index already exists"
INDEX_EXISTS_HELP = "Please choose a different name for your index or use the existing index."
PROJECT_CHANGE_LOG_MESSAGE = "Project association changed for index"


def _update_datasource_scheduler(
    user_id: str,
    index_info: IndexInfo,
    cron_expression: str,
    timezone: Optional[str] = None,
) -> None:
    """
    Update or create scheduler settings for a datasource.
    If cron_expression is empty string, deletes existing schedule.

    Args:
        user_id: ID of the user
        index_info: IndexInfo object for the datasource
        cron_expression: Cron expression for scheduling, or empty string to remove schedule
        timezone: Optional IANA timezone name (e.g. 'Europe/Warsaw')
    """
    from codemie.service.settings.scheduler_settings_service import (
        SchedulerSettingsService,
        datasource_schedule_type,
    )

    SchedulerSettingsService.handle_schedule(
        user_id=user_id,
        project_name=index_info.project_name,
        resource_id=index_info.id,
        resource_name=index_info.repo_name,
        cron_expression=cron_expression,
        timezone=timezone,
        setting_type=datasource_schedule_type(index_info.project_space_visible),
    )


def _index_unique_check(project_name, repo_name):
    if IndexInfo.filter_by_project_and_repo(project_name=project_name, repo_name=repo_name):
        raise ExtendedHTTPException(
            code=status.HTTP_409_CONFLICT,
            message=INDEX_EXISTS_MESSAGE,
            details=f"An index with the name '{repo_name}' already exists in the project '{project_name}'.",
            help=INDEX_EXISTS_HELP,
        )


def _kb_demo_user_check(user):
    """Check if user is demo user and has already indexed a repository"""
    if user.is_demo_user:
        existing_repos = KnowledgeBaseIndexInfo.get_by_user_id(user_id=user.id)

        if len(existing_repos) >= 1:
            raise ExtendedHTTPException(
                code=status.HTTP_403_FORBIDDEN,
                message="Repository limit reached",
                details="Demo users are allowed to index only one repository. You have already reached this limit.",
                help="To index additional repositories, please upgrade your account "
                "or remove your existing indexed repository.",
            )


def _validate_git_credentials(user_id: str, project_name: str, repo_link: str, setting_id: str) -> None:
    """
    Validates git credentials by attempting to retrieve them.

    Args:
        user_id: The user ID
        project_name: The project name
        repo_link: The repository link
        setting_id: The git integration setting ID

    Raises:
        ExtendedHTTPException: If credentials are invalid or missing required fields
    """
    if not setting_id:
        try:
            GitBatchLoader.test_public_access(repo_link)
        except ConnectionException:
            raise ExtendedHTTPException(
                code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                message="Repository Not Publicly Accessible",
                details="The repository URL is not accessible without authentication. "
                "Please select a Git integration to provide credentials.",
                help="Go to Settings > Integrations and add a Git integration, "
                "then select it when creating the datasource.",
            )
        return

    try:
        SettingsService.get_git_creds(
            user_id=user_id,
            project_name=project_name,
            repo_link=repo_link,
            setting_id=setting_id,
        )
    except Exception as e:
        error_message = str(e)
        if "Field required" in error_message and "token" in error_message:
            raise ExtendedHTTPException(
                code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                message="Invalid Git Integration Configuration",
                details="The selected git integration is missing a required token. "
                "Please ensure your git integration has a valid access token configured, not just a token alias.",
                help="Go to Settings > Integrations and add a valid token to the git integration.",
            ) from e
        else:
            raise ExtendedHTTPException(
                code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                message="Git Integration Error",
                details=f"Failed to validate git credentials: {error_message}",
                help="Please check your git integration settings.",
            ) from e


def _validate_project_change(new_project_name: str, current_project_name: str, repo_name: str, user: User):
    """Validates project change request and raises appropriate exceptions if invalid.

    Args:
        new_project_name: Target project name
        current_project_name: Current project name
        repo_name: Repository/datasource name
        user: Current user making the request

    Raises:
        ExtendedHTTPException: If project change validation fails
    """
    if not new_project_name or new_project_name == current_project_name:
        return

    # Verify target project exists
    try:
        Application.get_by_id(new_project_name)
    except (NotFoundError, KeyError) as e:
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message=APPLICATION_NOT_FOUND_MESSAGE,
            details=f"The application with name '{new_project_name}' could not be found in the system.",
            help=APPLICATION_NOT_FOUND_HELP,
        ) from e

    # Check if user has access to the target project
    if not user.has_access_to_application(new_project_name):
        raise ExtendedHTTPException(
            code=status.HTTP_403_FORBIDDEN,
            message=ACCESS_DENIED_MESSAGE,
            details=f"You don't have permission for the project '{new_project_name}'.",
            help=CHECK_PERMISSIONS_MESSAGE,
        )

    # Check if there's an existing index with same name in target project
    existing_index = IndexInfo.filter_by_project_and_repo(project_name=new_project_name, repo_name=repo_name)
    if existing_index:
        raise ExtendedHTTPException(
            code=status.HTTP_409_CONFLICT,
            message=INDEX_EXISTS_MESSAGE,
            details=f"An index with the name '{repo_name}' already exists in the project '{new_project_name}'.",
            help=INDEX_EXISTS_HELP,
        )


def _require_full_reindex_for_embedding_model(
    name: str, embedding_model: str | None, kb_index: KnowledgeBaseIndexInfo, full_reindex: bool
) -> None:
    """Stored vectors come from the old model: a different model is applied only together with a full reindex,
    otherwise KB search would embed queries with the new model against old-model vectors.
    """
    if not embedding_model or full_reindex:
        return
    # A datasource without a stored model was embedded with the default one.
    if embedding_model == (kb_index.embeddings_model or llm_service.default_embedding_model):
        return
    raise ExtendedHTTPException(
        code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        message="Changing the embedding model requires a full reindex",
        details=(
            f"The datasource '{name}' was indexed with a different embedding model. "
            "Pass full_reindex=true to apply the new model."
        ),
        help="Re-send the request with full_reindex=true to change the embedding model.",
    )


def validate_sharing_fields_change(
    user: User,
    index_info: IndexInfo,
    *,
    read_only: bool | None,
    project_space_visible: bool | None,
    new_project_name: str | None,
) -> None:
    """Raise 403 unless owner, project admin or platform admin when a sent value differs from the stored one.

    `None` means unchanged. A project move is checked against the current project's roles;
    `_validate_project_change` still checks the target project.

    Known limitation: only `read_only`, `project_space_visible` and the project are guarded. A member with
    WRITE can still change `auth_type`, `setting_id` and the access token of a shared source, because
    refreshing credentials is an existing member workflow. A token that does not match `read_only` is
    still rejected by `validate_sharepoint_token_scope`.
    """
    stored_read_only = index_info.sharepoint.read_only if index_info.sharepoint else False
    changes_sharing = (
        (read_only is not None and read_only != stored_read_only)
        or (project_space_visible is not None and project_space_visible != index_info.project_space_visible)
        or (new_project_name is not None and new_project_name != index_info.project_name)
    )
    if not changes_sharing:
        return
    if index_info.is_owned_by(user) or index_info.is_managed_by(user) or user.is_admin:
        return
    raise ExtendedHTTPException(
        code=status.HTTP_403_FORBIDDEN,
        message=ACCESS_DENIED_MESSAGE,
        details=(
            "Only the owner, a project admin or a platform admin can change read_only, "
            "project_space_visible or the project of a data source."
        ),
        help=CHECK_PERMISSIONS_MESSAGE,
    )


def _decode_jwt_claims(token: str) -> dict[str, object]:
    """Decode a JWT payload without verifying the signature; empty dict when it cannot be decoded."""
    try:
        payload_b64 = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
    except Exception:
        return {}
    return claims if isinstance(claims, dict) else {}


_WRITE_SCOPE_MARKERS = ("readwrite", "manage", "fullcontrol")


def _token_scopes(access_token: str) -> list[str]:
    """Delegated scopes (`scp`) and application roles (`roles`) of an unverified token."""
    claims = _decode_jwt_claims(access_token)
    roles = claims.get("roles")
    role_list = [str(role) for role in roles] if isinstance(roles, list) else []
    return str(claims.get("scp") or "").split() + role_list


def validate_sharepoint_token_scope(access_token: str, read_only: bool) -> None:
    """Raise 422 when a read-only data source gets a token that is write-capable or whose scopes are unknown.

    Write-capable means a scope containing ReadWrite, Manage or FullControl (case-insensitive).

    This is a sanity check, not a security boundary: the token signature is not verified and a write
    scope with any other name passes. Microsoft's consent screen and the app registration decide what
    the token can really do.
    """
    if not read_only:
        return
    scopes = _token_scopes(access_token)
    if not scopes:
        raise ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
            details=(
                "The data source is read-only but the scopes of the access token cannot be determined. "
                "Sign in again with read-only access or set read_only to false."
            ),
            help=INVALID_INPUT_PARAMETERS_HELP,
        )
    write_scopes = [scope for scope in scopes if any(marker in scope.lower() for marker in _WRITE_SCOPE_MARKERS)]
    if write_scopes:
        raise ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
            details=(
                "The data source is read-only but the access token grants write scopes "
                f"({', '.join(write_scopes)}). Sign in again with read-only access or set read_only to false."
            ),
            help=INVALID_INPUT_PARAMETERS_HELP,
        )
