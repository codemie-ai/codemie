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
import time
from contextlib import nullcontext
from typing import NoReturn

from codemie_tools.base.models import CredentialTypes
from fastapi import APIRouter, BackgroundTasks, status
from starlette.requests import Request

from codemie.configs import logger
from codemie.core.ability import Ability, Action
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import (
    BaseResponse,
)
from codemie.datasource.exceptions import (
    InvalidQueryException,
    MissingIntegrationException,
    SharePointAccessException,
    SharePointAuthException,
    SharePointUnavailableException,
    UnauthorizedException,
)
from codemie.datasource.loader.sharepoint_loader import SHAREPOINT_TOKEN_MISSING_CAUSE, build_sharepoint_auth_message
from codemie.datasource.sharepoint.sharepoint_datasource_processor import (
    SharePointDatasourceProcessor,
    SharePointProcessorConfig,
)
from codemie.rest_api.models.index import (
    IndexInfo,
    IndexKnowledgeBaseSharePointRequest,
    UpdateKnowledgeBaseSharePointRequest,
    KnowledgeBaseIndexInfo,
)
from codemie.rest_api.routers.utils import raise_forbidden
from codemie.rest_api.security.user import User
from codemie.rest_api.models.settings import Settings, SharePointCredentials
from codemie.service.settings.base_settings import SearchFields
from codemie.service.settings.settings import SettingsService

from codemie.rest_api.routers.index._common import (
    INDEX_NOT_FOUND_MESSAGE,
    INDEX_NOT_FOUND_HELP,
    INVALID_INPUT_PARAMETERS_HELP,
    INCORRECT_DATASOURCE_SETUP_MESSAGE,
    EDIT_SUCCESSFUL,
    SHAREPOINT_FETCH_RESTARTED,
    _update_datasource_scheduler,
    _index_unique_check,
    _kb_demo_user_check,
    _validate_project_change,
    validate_sharepoint_token_scope,
    validate_sharing_fields_change,
)


router = APIRouter()


def _parse_jwt_exp(token: str) -> int:
    """Decode a JWT payload without signature verification and return the exp claim.

    Falls back to one hour from now if the token cannot be decoded or has no exp claim.
    """
    try:
        payload_b64 = token.split(".")[1]
        # Add padding so base64 doesn't complain about incorrect lengths.
        payload = json.loads(base64.b64decode(payload_b64 + "=="))
        return int(payload["exp"])
    except Exception:
        return int(time.time()) + 3600


@router.post("/index/knowledge_base/sharepoint", status_code=status.HTTP_201_CREATED, response_model=BaseResponse)
def index_knowledge_base_sharepoint(
    request: IndexKnowledgeBaseSharePointRequest,
    raw_request: Request,
    background_tasks: BackgroundTasks,
) -> BaseResponse:
    user = raw_request.state.user
    _index_unique_check(request.project_name, request.name)
    _kb_demo_user_check(user)

    auth_type = request.auth_type or "integration"
    read_only = bool(request.read_only)  # omitted means full access, as before the flag existed
    if auth_type in ("oauth_codemie", "oauth_custom"):
        if not request.access_token:
            raise ExtendedHTTPException(
                code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
                details="access_token is required when auth_type is 'oauth_codemie' or 'oauth_custom'",
                help=INVALID_INPUT_PARAMETERS_HELP,
            )
        validate_sharepoint_token_scope(request.access_token, read_only)
        sharepoint_creds = SharePointCredentials(
            auth_type="oauth",
            access_token=request.access_token,
            expires_at=_parse_jwt_exp(request.access_token),
        )
    else:
        sharepoint_creds = SettingsService.get_sharepoint_creds(
            user_id=user.id,
            project_name=request.project_name,
            setting_id=request.setting_id,
        )

    try:
        SharePointDatasourceProcessor.check_sharepoint_connection(
            credentials=sharepoint_creds,
            site_url=request.site_url,
            include_pages=request.include_pages,
            include_documents=request.include_documents,
            include_lists=request.include_lists,
        )
    except Exception as e:
        raise ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
            details=str(e),
            help=INVALID_INPUT_PARAMETERS_HELP,
        ) from e

    datasource_processor = SharePointDatasourceProcessor(
        datasource_name=request.name,
        user=user,
        project_name=request.project_name,
        credentials=sharepoint_creds,
        sp_config=SharePointProcessorConfig(
            site_url=request.site_url,
            include_pages=request.include_pages,
            include_documents=request.include_documents,
            include_lists=request.include_lists,
            max_file_size_mb=request.max_file_size_mb,
            files_filter=request.files_filter or "",
            description=request.description,
            project_space_visible=request.project_space_visible,
            auth_type=auth_type,
            oauth_client_id=request.oauth_client_id,
            oauth_tenant_id=request.oauth_tenant_id,
            read_only=read_only,
            read_only_verified=auth_type in ("oauth_codemie", "oauth_custom") and read_only,
        ),
        setting_id=request.setting_id,
        request_uuid=raw_request.state.uuid,
        embedding_model=request.embedding_model,
        guardrail_assignments=request.guardrail_assignments,
        cron_expression=request.cron_expression,
    )

    datasource_processor.schedule(background_tasks)
    return BaseResponse(message=f"Indexing of datasource {request.name} has been started in the background")


def _get_sharepoint_creds_for_reindex(
    request: UpdateKnowledgeBaseSharePointRequest,
    user: User,
    kb_index: KnowledgeBaseIndexInfo,
    effective_read_only: bool = True,
) -> tuple[SharePointCredentials, str]:
    """Resolve SharePoint credentials and effective auth type for reindex."""
    stored_auth_type = kb_index.sharepoint.auth_type or "integration"
    effective_auth_type = request.auth_type if request.auth_type is not None else stored_auth_type
    if effective_auth_type in ("oauth_codemie", "oauth_custom"):
        if not request.access_token:
            raise ExtendedHTTPException(
                code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
                details="access_token is required when auth_type is 'oauth_codemie' or 'oauth_custom'",
                help=INVALID_INPUT_PARAMETERS_HELP,
            )
        validate_sharepoint_token_scope(request.access_token, effective_read_only)
        creds = SharePointCredentials(
            auth_type="oauth",
            access_token=request.access_token,
            expires_at=_parse_jwt_exp(request.access_token),
        )
    else:
        creds = SettingsService.get_sharepoint_creds(
            user_id=user.id,
            project_name=request.project_name,
            setting_id=request.setting_id if request.setting_id is not None else kb_index.setting_id,
        )
    return creds, effective_auth_type


def _create_sharepoint_processor_for_reindex(  # noqa: PLR0913  # existing helper; run_token adds one argument
    request: UpdateKnowledgeBaseSharePointRequest,
    user: User,
    kb_index: KnowledgeBaseIndexInfo,
    credentials: SharePointCredentials,
    effective_auth_type: str,
    effective_read_only: bool,
    cron_expression_provided: bool,
    request_uuid: str,
    run_token: str | None = None,
) -> SharePointDatasourceProcessor:
    """Construct a SharePointDatasourceProcessor for a reindex run, merging request and stored values."""
    stored_files_filter = kb_index.sharepoint.files_filter or ""
    return SharePointDatasourceProcessor(
        datasource_name=request.name,
        user=user,
        project_name=request.project_name,
        credentials=credentials,
        sp_config=SharePointProcessorConfig(
            site_url=request.site_url if request.site_url is not None else kb_index.sharepoint.site_url,
            include_pages=(
                request.include_pages if request.include_pages is not None else kb_index.sharepoint.include_pages
            ),
            include_documents=(
                request.include_documents
                if request.include_documents is not None
                else kb_index.sharepoint.include_documents
            ),
            include_lists=(
                request.include_lists if request.include_lists is not None else kb_index.sharepoint.include_lists
            ),
            max_file_size_mb=(
                request.max_file_size_mb
                if request.max_file_size_mb is not None
                else kb_index.sharepoint.max_file_size_mb
            ),
            files_filter=request.files_filter if request.files_filter is not None else stored_files_filter,
            description=request.description if request.description is not None else kb_index.description,
            project_space_visible=(
                request.project_space_visible
                if request.project_space_visible is not None
                else kb_index.project_space_visible
            ),
            auth_type=effective_auth_type,
            oauth_client_id=(
                request.oauth_client_id if request.oauth_client_id is not None else kb_index.sharepoint.oauth_client_id
            ),
            oauth_tenant_id=(
                request.oauth_tenant_id if request.oauth_tenant_id is not None else kb_index.sharepoint.oauth_tenant_id
            ),
            read_only=effective_read_only,
            # The token in this request passed the scope check before the processor was built
            read_only_verified=bool(request.access_token)
            and effective_auth_type in ("oauth_codemie", "oauth_custom")
            and effective_read_only,
        ),
        setting_id=request.setting_id if request.setting_id is not None else kb_index.setting_id,
        index_info=kb_index,
        request_uuid=request_uuid,
        cron_expression=request.cron_expression if cron_expression_provided else None,
        run_token=run_token,
    )


_OAUTH_AUTH_TYPES = ("oauth_codemie", "oauth_custom")
_INTEGRATION_NOT_FOUND_TEXT = (
    "The SharePoint integration for this datasource could not be found. "
    'Select an existing integration on the edit page, then use "Save & Reindex".'
)
_PRECHECK_UNAVAILABLE_TEXT = (
    "SharePoint site {site_url} could not be checked right now. "
    "Nothing was saved and the current fetch was left as it is. Try saving again in a few minutes."
)
_PRECHECK_REJECTED_TEXT = (
    'SharePoint rejected the request for site {site_url}. Check the site URL, then use "Save & Reindex".'
)
_PRECHECK_INCOMPLETE_INTEGRATION_TEXT = (
    "The SharePoint integration for this datasource is incomplete. "
    'Complete the integration credentials, then use "Save & Reindex".'
)


def _is_recovery_save(
    index: IndexInfo, request: UpdateKnowledgeBaseSharePointRequest, setting: Settings | None
) -> bool:
    """True when a plain Save on a datasource stuck in Fetching changes something the fetch depends on.

    The caller guarantees full_reindex=False. `setting` is the integration resolved with the job's
    fallback (None when it is not found or auth is not integration-based).
    """
    if index.is_fetching is not True or index.sharepoint is None:
        return False
    stored = index.sharepoint
    changes = (
        (request.site_url, stored.site_url),
        (request.setting_id, index.setting_id),
        (request.auth_type, stored.auth_type),
        (request.oauth_client_id, stored.oauth_client_id),
        (request.oauth_tenant_id, stored.oauth_tenant_id),
        (request.include_pages, stored.include_pages),
        (request.include_documents, stored.include_documents),
        (request.include_lists, stored.include_lists),
        (request.files_filter, stored.files_filter or ""),
        (request.max_file_size_mb, stored.max_file_size_mb),
    )
    if request.access_token or any(new is not None and new != old for new, old in changes):
        return True

    effective_auth_type = request.auth_type if request.auth_type is not None else stored.auth_type
    if effective_auth_type in _OAUTH_AUTH_TYPES:
        return False
    if setting is None:
        # The integration is gone: the job would fail on it, so surface that now.
        return True
    return index.fetch_started_at is None or (
        setting.update_date is not None and setting.update_date > index.fetch_started_at
    )


def _detect_recovery_save(
    request: UpdateKnowledgeBaseSharePointRequest, user: User, kb_index: KnowledgeBaseIndexInfo
) -> bool:
    if kb_index.is_fetching is not True or kb_index.sharepoint is None:
        return False
    effective_auth_type = request.auth_type if request.auth_type is not None else kb_index.sharepoint.auth_type
    setting = None
    if effective_auth_type not in _OAUTH_AUTH_TYPES:
        try:
            setting = SettingsService.retrieve_setting(
                {
                    SearchFields.USER_ID: user.id,
                    SearchFields.CREDENTIAL_TYPE: CredentialTypes.SHAREPOINT,
                    SearchFields.PROJECT_NAME: request.project_name,
                },
                None,
                request.setting_id if request.setting_id is not None else kb_index.setting_id,
            )
        except Exception as e:
            # Treated as a failed pre-check by the recovery branch
            logger.error(f"Could not load the SharePoint integration for '{kb_index.id}': {e}")
            return True
    return _is_recovery_save(kb_index, request, setting)


def _precheck_error_text(error: Exception, site_url: str) -> str | None:
    """User-terms text for a pre-check failure the user must fix; never leaks ids, codes or raw
    exceptions. None when the failure says nothing about the details (SharePoint unreachable, or
    an unexpected error), so the save can be retried as it is.
    """
    rejected_text = _PRECHECK_REJECTED_TEXT.format(site_url=site_url)
    if isinstance(error, ExtendedHTTPException) and error.code < status.HTTP_500_INTERNAL_SERVER_ERROR:
        return error.details or rejected_text
    if isinstance(error, ValueError):
        return _INTEGRATION_NOT_FOUND_TEXT
    if isinstance(error, SharePointAuthException | SharePointAccessException):
        return str(error) or rejected_text
    if isinstance(error, MissingIntegrationException):
        return _PRECHECK_INCOMPLETE_INTEGRATION_TEXT
    unavailable = isinstance(error, SharePointUnavailableException)
    if not unavailable and isinstance(error, UnauthorizedException | InvalidQueryException):
        logger.warning(f"SharePoint recovery pre-check was rejected for {site_url}: {error}")
        return rejected_text
    log = logger.warning if unavailable else logger.error
    log(f"SharePoint recovery pre-check could not check {site_url}: {error}")
    return None


def _raise_precheck_failed(details: str) -> NoReturn:
    raise ExtendedHTTPException(
        code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
        details=details,
        help=INVALID_INPUT_PARAMETERS_HELP,
    )


def _recovery_precheck(
    request: UpdateKnowledgeBaseSharePointRequest,
    user: User,
    kb_index: KnowledgeBaseIndexInfo,
    effective_read_only: bool,
) -> tuple[SharePointCredentials | None, str, str | None]:
    """Run the connection check with the merged stored and requested values.

    Returns (credentials, effective_auth_type, error_text); error_text is None when the check passed.
    Rejects the save with 422, leaving the row and its running fetch alone, when SharePoint could
    not be checked at all.
    """
    stored = kb_index.sharepoint
    site_url = request.site_url if request.site_url is not None else stored.site_url
    effective_auth_type = request.auth_type if request.auth_type is not None else stored.auth_type
    try:
        if effective_auth_type in _OAUTH_AUTH_TYPES and not request.access_token:
            return (
                None,
                effective_auth_type,
                build_sharepoint_auth_message(site_url, SHAREPOINT_TOKEN_MISSING_CAUSE, oauth=True),
            )
        credentials, effective_auth_type = _get_sharepoint_creds_for_reindex(
            request, user, kb_index, effective_read_only
        )
        SharePointDatasourceProcessor.check_sharepoint_connection(
            credentials=credentials,
            site_url=site_url,
            include_pages=request.include_pages if request.include_pages is not None else stored.include_pages,
            include_documents=(
                request.include_documents if request.include_documents is not None else stored.include_documents
            ),
            include_lists=request.include_lists if request.include_lists is not None else stored.include_lists,
        )
    except Exception as e:
        error_text = _precheck_error_text(e, site_url)
        if error_text is None:
            _raise_precheck_failed(_PRECHECK_UNAVAILABLE_TEXT.format(site_url=site_url))
        return None, effective_auth_type, error_text
    return credentials, effective_auth_type, None


def _restart_fetch_after_recovery_save(  # noqa: PLR0913  # effective_read_only joins the existing arguments
    request: UpdateKnowledgeBaseSharePointRequest,
    user: User,
    kb_index: KnowledgeBaseIndexInfo,
    credentials: SharePointCredentials,
    effective_auth_type: str,
    effective_read_only: bool,
    raw_request: Request,
    background_tasks: BackgroundTasks,
) -> BaseResponse:
    """Start a fresh fetch under a new run token after a passing recovery pre-check."""
    run_token = IndexInfo.rotate_run_token(kb_index.id, set_fetch_start=True)
    # The scheduler update already ran in the caller, so the processor gets no cron expression
    datasource_processor = _create_sharepoint_processor_for_reindex(
        request,
        user,
        kb_index,
        credentials,
        effective_auth_type,
        effective_read_only,
        False,
        raw_request.state.uuid,
        run_token=run_token,
    )
    logger.info(f"Restarting SharePoint fetch after a recovery save. Name={request.name}")
    datasource_processor.schedule(background_tasks, datasource_processor.reprocess)
    return BaseResponse(message=SHAREPOINT_FETCH_RESTARTED)


def _update_sharepoint_index_config(
    kb_index: KnowledgeBaseIndexInfo, request: UpdateKnowledgeBaseSharePointRequest, user: User
) -> None:
    kb_index.update_index(
        user=user,
        description=request.description,
        project_space_visible=request.project_space_visible,
        site_url=request.site_url,
        include_pages=request.include_pages,
        include_documents=request.include_documents,
        include_lists=request.include_lists,
        max_file_size_mb=request.max_file_size_mb,
        files_filter=request.files_filter,
        auth_type=request.auth_type,
        oauth_client_id=request.oauth_client_id,
        oauth_tenant_id=request.oauth_tenant_id,
        read_only=request.read_only,
        reset_error=False,
        setting_id=request.setting_id,
        embeddings_model=request.embedding_model,
        project_name=request.new_project_name,
        guardrail_assignments=request.guardrail_assignments,
    )


def _run_recovery_precheck(request, user, kb_index, effective_read_only: bool) -> tuple:
    """Run the recovery pre-check. Details the user must fix mark the row Error; the save gets a 422."""
    credentials, auth_type, error_text = _recovery_precheck(request, user, kb_index, effective_read_only)
    if error_text is None:
        return credentials, auth_type
    if IndexInfo.rotate_run_token(kb_index.id, error_text=error_text, unchanged_row=kb_index) is None:
        # The fetch ended, or a newer save restarted it, while the pre-check ran: its state stands.
        logger.info(f"SharePoint datasource '{kb_index.id}' changed run state during the pre-check")
    _raise_precheck_failed(error_text)


def _update_sharepoint_scheduler(request, user, kb_index) -> None:
    """Apply the cron schedule, except for OAuth datasources whose tokens do not outlive a run."""
    stored_auth_type = kb_index.sharepoint.auth_type if kb_index.sharepoint else "integration"
    if stored_auth_type in ("oauth_codemie", "oauth_custom"):
        logger.info(
            f"Skipping scheduler update for SharePoint datasource '{kb_index.id}' "
            f"with auth_type={stored_auth_type}: OAuth tokens are short-lived and cleared after indexing"
        )
        return
    _update_datasource_scheduler(user.id, kb_index, request.cron_expression, timezone=request.timezone)


def _validate_read_only_update(
    request: UpdateKnowledgeBaseSharePointRequest, kb_index: KnowledgeBaseIndexInfo, full_reindex: bool = False
) -> bool:
    """Reconcile the read_only flag with the token sent on update; return the effective flag.

    Changing the flag on OAuth auth needs a fresh token, applied by a reindex (a plain save does not store it),
    and any OAuth token sent is checked against it.
    """
    stored_read_only = kb_index.sharepoint.read_only if kb_index.sharepoint else False
    effective_read_only = request.read_only if request.read_only is not None else stored_read_only
    stored_auth_type = kb_index.sharepoint.auth_type if kb_index.sharepoint else "integration"
    effective_auth_type = request.auth_type if request.auth_type is not None else stored_auth_type
    if effective_auth_type not in ("oauth_codemie", "oauth_custom"):
        return effective_read_only

    if request.read_only is not None and request.read_only != stored_read_only and not request.access_token:
        raise ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
            details="Changing read-only access needs a new Microsoft sign-in. Re-authenticate, then save.",
            help=INVALID_INPUT_PARAMETERS_HELP,
        )
    if request.read_only is not None and request.read_only != stored_read_only and not full_reindex:
        raise ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
            details="Changing read-only access is applied by Save & Reindex, which installs the new Microsoft sign-in.",
            help=INVALID_INPUT_PARAMETERS_HELP,
        )
    if request.access_token:
        validate_sharepoint_token_scope(request.access_token, effective_read_only)
    return effective_read_only


@router.put("/index/knowledge_base/sharepoint", status_code=status.HTTP_200_OK, response_model=BaseResponse)
def update_knowledge_base_sharepoint(
    request: UpdateKnowledgeBaseSharePointRequest,
    raw_request: Request,
    background_tasks: BackgroundTasks,
    full_reindex: bool = False,
) -> BaseResponse:
    user = raw_request.state.user
    cron_expression_provided = 'cron_expression' in request.model_fields_set

    kb_search_results = KnowledgeBaseIndexInfo.filter_by_project_and_repo(
        project_name=request.project_name,
        repo_name=request.name,
    )

    if not kb_search_results:
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message=INDEX_NOT_FOUND_MESSAGE,
            details=f"The index with name '{request.name}' in project '{request.project_name}' could not be found.",
            help=INDEX_NOT_FOUND_HELP,
        )

    kb_index = kb_search_results[0]

    if not Ability(user).can(Action.WRITE, kb_index):
        raise_forbidden("update")

    validate_sharing_fields_change(
        user,
        kb_index,
        read_only=request.read_only,
        project_space_visible=request.project_space_visible,
        new_project_name=request.new_project_name,
    )
    _validate_project_change(request.new_project_name, request.project_name, request.name, user)
    effective_read_only = _validate_read_only_update(request, kb_index, full_reindex)

    # Resolve and validate reindex credentials before persisting anything, so a 422 leaves no partial update.
    reindex_creds: tuple[SharePointCredentials, str] | None = None
    if full_reindex:
        if kb_index.sharepoint is None:
            raise ExtendedHTTPException(
                code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                message=INCORRECT_DATASOURCE_SETUP_MESSAGE,
                details=(
                    "SharePoint configuration not found for this datasource. Provide all required fields explicitly."
                ),
                help=INVALID_INPUT_PARAMETERS_HELP,
            )
        reindex_creds = _get_sharepoint_creds_for_reindex(request, user, kb_index, effective_read_only)

    recovery_credentials = None
    recovery_auth_type = ""
    is_recovery = not full_reindex and _detect_recovery_save(request, user, kb_index)
    if is_recovery:
        recovery_credentials, recovery_auth_type = _run_recovery_precheck(request, user, kb_index, effective_read_only)

    # A plain save writes config only: a concurrent fetch sweep or rotation owns the run state
    # (Fetching/Error, text, stored OAuth token). The reindex and recovery paths reset it next.
    preserve_run_state = kb_index.preserving_run_state() if not full_reindex and not is_recovery else nullcontext()
    with preserve_run_state:
        _update_sharepoint_index_config(kb_index, request, user)

    if not full_reindex:
        if cron_expression_provided:
            _update_sharepoint_scheduler(request, user, kb_index)
        if is_recovery:
            return _restart_fetch_after_recovery_save(
                request,
                user,
                kb_index,
                recovery_credentials,
                recovery_auth_type,
                effective_read_only,
                raw_request,
                background_tasks,
            )
        return BaseResponse(message=EDIT_SUCCESSFUL)

    credentials, effective_auth_type = reindex_creds
    # Rotate only once every check has passed, so a rejected request leaves the running job alone
    run_token = IndexInfo.rotate_run_token(kb_index.id)
    datasource_processor = _create_sharepoint_processor_for_reindex(
        request,
        user,
        kb_index,
        credentials,
        effective_auth_type,
        effective_read_only,
        cron_expression_provided,
        raw_request.state.uuid,
        run_token=run_token,
    )

    logger.info(f"Reindexing SharePoint datasource. Name={request.name}")
    datasource_processor.schedule(background_tasks, datasource_processor.reprocess)
    return BaseResponse(message=f"Indexing of datasource {request.name} has been started in the background")
