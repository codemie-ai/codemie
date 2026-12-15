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

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, HTTPException, status, Depends, BackgroundTasks
from pydantic import BaseModel
from sqlmodel import Session

from codemie.clients.postgres import get_session, transactional_session
from codemie.rest_api.dependencies.core import require_core
from codemie.configs import config
from codemie.configs.llm_config import ModelStatus
from codemie.core.exceptions import ExtendedHTTPException, ModelNotSelectableError, ValidationException
from codemie.core.models import (
    Application,
    ApplicationInfo,
    ApplicationRequest,
    ApplicationsResponse,
    BaseResponse,
    BaseResponseWithData,
    LLMBulkRetirementRequest,
    LLMModelRetireRequest,
    LLMModelStatusBulkUpdateRequest,
    LLMModelStatusUpdateRequest,
    LLMRetirementRequest,
)
from codemie.repository.llm_model_status_repository import LLMModelStatusRepository
from codemie.rest_api.models.admin_global_default_api import AdminGlobalDefaultRequest, AdminGlobalDefaultResponse
from codemie.rest_api.models.admin_llm_model_api import AdminLLMModelResponse
from codemie.rest_api.models.conversation import (
    Conversation,
    FinalOperatorFeedback,
    Operator,
)
from codemie.rest_api.models.standard import FinalFeedbackRequest
from codemie.rest_api.security.authentication import (
    authenticate,
    admin_access_only,
    admin_or_maintainer_or_auditor_access,
)
from codemie.rest_api.security.user import User
from codemie.service.llm_service.llm_service import llm_service
from codemie.service.monitoring.project_monitoring_service import ProjectMonitoringService
from codemie.service.platform.platform_indexing_service import PlatformIndexingService
from codemie.configs.logger import logger

router = APIRouter(tags=["Admin"], prefix="/v1", dependencies=[Depends(authenticate)])


def _admin_global_default_response() -> AdminGlobalDefaultResponse:
    choice = llm_service.get_admin_global_default_choice()
    resolution = llm_service.resolve_global_default(llm_service.get_all_llm_model_info())
    return AdminGlobalDefaultResponse(
        saved_base_name=choice.base_name if choice else None,
        updated_by_id=choice.updated_by_id if choice else None,
        updated_by_name=choice.updated_by_name if choice else None,
        updated_at=choice.updated_at if choice else None,
        effective_base_name=resolution.model.base_name if resolution.model else None,
        source=resolution.source,
        temporary_fallback=choice is not None and resolution.source != "admin",
    )


@router.get(
    "/admin/llm/default",
    response_model=AdminGlobalDefaultResponse,
    dependencies=[Depends(admin_access_only)],
)
def get_admin_llm_default() -> AdminGlobalDefaultResponse:
    return _admin_global_default_response()


@router.put(
    "/admin/llm/default",
    response_model=AdminGlobalDefaultResponse,
    dependencies=[Depends(admin_access_only)],
)
def set_admin_llm_default(
    request: AdminGlobalDefaultRequest,
    admin: User = Depends(authenticate),
) -> AdminGlobalDefaultResponse:
    try:
        llm_service.set_admin_global_default(request.base_name, admin.id, admin.name or admin.id)
    except (ValidationException, ModelNotSelectableError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return _admin_global_default_response()


@router.delete(
    "/admin/llm/default",
    response_model=AdminGlobalDefaultResponse,
    dependencies=[Depends(admin_access_only)],
)
def clear_admin_llm_default() -> AdminGlobalDefaultResponse:
    llm_service.clear_admin_global_default()
    return _admin_global_default_response()


@router.get(
    "/admin/applications",
    status_code=status.HTTP_200_OK,
    response_model=ApplicationsResponse,
    dependencies=[Depends(admin_or_maintainer_or_auditor_access)],
)
def get_applications(search: str = None, limit: int = None):
    applications = Application.search_by_name(name_query=search, limit=limit)
    result = [ApplicationInfo(name=app.name, display_name=app.display_name) for app in applications]

    return ApplicationsResponse(applications=result)


@router.post(
    "/admin/application",
    status_code=status.HTTP_200_OK,
    response_model=BaseResponse,
    dependencies=[Depends(admin_access_only)],
)
def add_application(application: ApplicationRequest, admin: User = Depends(authenticate)):
    from codemie.service.user.application_service import application_service

    app = application_service.create_application(application.name)
    ProjectMonitoringService.send_project_creation_metric(
        user=admin,
        project_name=app.name,
    )

    return BaseResponse(message=f"Application {application} has been created")


@router.get(
    "/admin/users/{user_id}/conversations/{conversation_id}",
    response_model=Conversation,
    dependencies=[Depends(admin_access_only), Depends(require_core)],
)
async def get_conversation_by_ids(user_id: str, conversation_id: str) -> Conversation:
    """
    Get a conversation document by provided user id and conversation id
    """
    return Conversation.get_by_fields({"conversation_id": conversation_id, "user_id": user_id})


@router.put(
    "/admin/users/{user_id}/conversations/{conversation_id}/feedback",
    response_model=Conversation,
    dependencies=[Depends(admin_access_only), Depends(require_core)],
)
async def update_conversation_final_feedback(
    user_id: str,
    conversation_id: str,
    request: FinalFeedbackRequest,
    admin: User = Depends(authenticate),
) -> Conversation:
    """
    Update chat with final operator chat feedback
    """
    chat = Conversation.get_by_fields({"user_id": user_id, "conversation_id": conversation_id})

    if chat.final_operator_mark:
        mark = chat.final_operator_mark.copy(update=request.dict())
    else:
        mark = FinalOperatorFeedback(**request.dict())
        mark.date = datetime.now()

    mark.operator = Operator(user_id=admin.id, name=admin.name)
    chat.final_operator_mark = mark
    chat.update()
    return chat


@router.get("/speech/config", dependencies=[Depends(admin_access_only)])
def get_speech_token():
    service_config = {
        'token': config.AZURE_SPEECH_SERVICE_KEY,
        'region': config.AZURE_SPEECH_REGION,
        'stt_wss_url': f"wss://{config.AZURE_SPEECH_REGION}.stt.speech.microsoft.com/speech/universal/v2",
        'tts_url': f"https://{config.AZURE_SPEECH_REGION}.tts.speech.microsoft.com/cognitiveservices/avatar/relay/token/v1",
    }
    return service_config


@router.post(
    "/admin/marketplace/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=BaseResponse,
    dependencies=[Depends(admin_access_only)],
)
async def reindex_marketplace_assistants(
    background_tasks: BackgroundTasks,
    admin: User = Depends(authenticate),
):
    """
    Trigger reindexing of marketplace assistants datasource.

    This endpoint is admin-only and triggers a background task to:
    1. Sync all platform datasources (marketplace assistants)
    2. Reindex published assistants into the marketplace index

    The operation runs in the background and returns immediately.

    Returns:
        BaseResponse with status message
    """
    # This endpoint predates the marketplace management (moderation/review)
    # feature and is not gated by its flag: it is the UI data-sources page's
    # reindex action for the marketplace_assistants platform datasource, and
    # every environment -- including ones that have not opted into the new
    # moderation flow -- still needs the ability to reconcile that index.
    # Gating it on `is_marketplace_management_enabled()` 404s reindexing for
    # everyone who hasn't opted in, which is the regression this comment
    # flagged; the moderation feature's own routes carry their own kill
    # switch (see `register_marketplace_management_router` in main.py) and
    # do not need this endpoint to also enforce it.
    logger.info(
        "Marketplace reindexing triggered by admin",
        extra={"admin_id": admin.id, "admin_name": admin.name},
    )

    def reindex_task():
        # This endpoint is the drain for the marketplace index backlog
        # (EXECUTION-PLAN 9.6, F-87). `PLATFORM_DATASOURCES_SYNC_ENABLED` is
        # False in most environments, so no full sync runs at startup and the
        # only writer is the per-publish incremental call -- which means any
        # assistant that became `is_global` another way is absent until this
        # runs. Measuring the divergence on both sides of the sync is what
        # turns "reindexing started" into a statement with a verifiable result.
        from codemie.service.marketplace_management.marketplace_index_sync import (
            measure_index_divergence,
        )

        try:
            before = measure_index_divergence(emit=False)
            logger.info(
                "Starting marketplace assistants reindexing",
                extra={"admin_id": admin.id, "admin_name": admin.name, "divergence_before": before},
            )
            results = PlatformIndexingService.sync_all_platform_datasources(user=admin)
            after = measure_index_divergence(emit=True)
            logger.info(
                "Marketplace reindexing completed",
                extra={
                    "results": results,
                    "total_indexed": sum(results.values()),
                    "admin_id": admin.id,
                    "divergence_before": before,
                    "divergence_after": after,
                },
            )
        except Exception as e:
            logger.error(
                f"Marketplace reindexing failed: {e}",
                exc_info=True,
                extra={"admin_id": admin.id},
            )
            # Re-measure so the log says where the index was left, not merely
            # that something went wrong part-way through.
            measure_index_divergence(emit=True)

    background_tasks.add_task(reindex_task)

    return BaseResponse(message="Marketplace assistants reindexing started in background. Check logs for progress.")


@router.get(
    "/admin/llm/reload",
    status_code=status.HTTP_200_OK,
    response_model=BaseResponse,
    dependencies=[Depends(admin_access_only)],
)
async def reload_llm_models(admin: User = Depends(authenticate)):
    """
    Reload LLM models from LiteLLM proxy without restarting the container.

    This endpoint is admin-only and allows reloading of LLM models from the LiteLLM proxy.
    It clears the models cache and reinitializes models from the proxy, making new models
    or configuration changes available without requiring a container restart.

    This is useful when:
    - New models are added to the LiteLLM proxy
    - Model configurations are updated
    - Model availability changes

    Returns:
        BaseResponse with success message and model counts
    """
    logger.info(
        "LLM models reload triggered by admin",
        extra={"admin_id": admin.id, "admin_name": admin.name},
    )

    try:
        from codemie.enterprise.litellm import require_litellm_enabled, get_available_models
        from codemie.service.llm_proxy.provider_registry import get_active_llm_proxy_provider
        from codemie.service.llm_service.llm_service import llm_service

        require_litellm_enabled()

        # Clear the models cache to force fresh fetch
        get_active_llm_proxy_provider().reload_models_cache()

        # Fetch fresh models from LiteLLM proxy
        models = get_available_models()

        # Reinitialize models in llm_service
        llm_service.initialize_default_litellm_models(models)

        message = (
            f"Successfully reloaded LLM models: {len(models.chat_models)} chat models, "
            f"{len(models.embedding_models)} embedding models"
        )

        logger.info(
            "LLM models reloaded successfully",
            extra={
                "admin_id": admin.id,
                "admin_name": admin.name,
                "chat_models_count": len(models.chat_models),
                "embedding_models_count": len(models.embedding_models),
            },
        )

        return BaseResponse(message=message)

    except Exception as e:
        error_message = f"Failed to reload LLM models: {str(e)}"
        logger.error(
            error_message,
            exc_info=True,
            extra={"admin_id": admin.id, "admin_name": admin.name},
        )
        return BaseResponse(message=error_message)


@router.post(
    "/admin/llm/retire",
    status_code=status.HTTP_200_OK,
    response_model=BaseResponseWithData,
    dependencies=[Depends(admin_access_only)],
)
def retire_llm_model(
    request: LLMRetirementRequest,
    admin: User = Depends(authenticate),
) -> BaseResponseWithData:
    """
    Retire a deprecated LLM model across all DB entities.

    Replaces all references to `deprecated_model` with `replacement_model` in:
    - assistants (llm_model_type column — all rows)
    - assistant_configurations (llm_model_type — latest version per assistant only)
    - workflows (assistants JSONB + yaml_config TEXT, Python-side YAML parsing)

    The existing update_date on all affected records is preserved.
    """
    from codemie.service.llm_retirement_service import llm_retirement_service

    logger.info(
        f"LLM model retirement triggered by admin '{admin.name or admin.id}': "
        f"deprecated='{request.deprecated_model}', replacement='{request.replacement_model}'"
    )

    result = llm_retirement_service.retire_model(
        deprecated_model=request.deprecated_model,
        replacement_model=request.replacement_model,
        check_models_existence=request.check_models_existence,
    )

    return BaseResponseWithData(
        message=f"Successfully retired model '{request.deprecated_model}' -> '{request.replacement_model}'",
        data={
            "assistants_updated": result.assistants_updated,
            "assistant_configurations_updated": result.assistant_configurations_updated,
            "workflows_updated": result.workflows_updated,
        },
    )


@router.post(
    "/admin/llm/retire/bulk",
    status_code=status.HTTP_200_OK,
    response_model=BaseResponseWithData,
    dependencies=[Depends(admin_access_only)],
)
def retire_llm_models_bulk(
    request: LLMBulkRetirementRequest,
    admin: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
) -> BaseResponseWithData:
    """
    Retire multiple deprecated LLM models in a single call.

    Each pair is processed independently in its own transaction — a failure
    on one pair does not affect the others. Per-item results (including
    errors) are returned in the response data.
    """
    from codemie.service.llm_retirement_service import llm_retirement_service

    logger.info(
        f"Bulk LLM retirement triggered by admin '{admin.name or admin.id}': {len(request.retirements)} pair(s)"
    )

    results = llm_retirement_service.retire_models_bulk(
        retirements=request.retirements,
        check_models_existence=request.check_models_existence,
    )

    succeeded = sum(1 for r in results if r.success)
    failed = len(results) - succeeded

    return BaseResponseWithData(
        message=f"Bulk retirement complete: {succeeded} succeeded, {failed} failed",
        data={
            "total": len(results),
            "succeeded": succeeded,
            "failed": failed,
            "results": [
                {
                    "deprecated_model": r.deprecated_model,
                    "replacement_model": r.replacement_model,
                    "success": r.success,
                    "assistants_updated": r.assistants_updated,
                    "assistant_configurations_updated": r.assistant_configurations_updated,
                    "workflows_updated": r.workflows_updated,
                    "error": r.error,
                }
                for r in results
            ],
        },
    )


@router.post(
    "/admin/llm/{base_name}/retire",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(admin_access_only)],
)
def retire_llm_model_with_status(
    base_name: str,
    request: LLMModelRetireRequest,
    admin: Annotated[User, Depends(authenticate)],
) -> BaseResponseWithData:
    """
    Migrate assets off a Deprecated model and mark it Retired, atomically.

    Assistants, assistant configurations and workflows that reference `base_name` are moved to
    `target_model`, and the model status becomes `retired` in the same transaction.
    """
    from codemie.service.llm_retirement_service import llm_retirement_service

    logger.info(
        f"LLM model retirement with status triggered by admin '{admin.name or admin.id}': "
        f"source='{base_name}', target='{request.target_model}'"
    )

    result = llm_retirement_service.retire_model_with_status(base_name, request.target_model, admin)

    return BaseResponseWithData(
        message=f"Successfully retired model '{base_name}' -> '{request.target_model}'",
        data={
            "assistants_updated": result.assistants_updated,
            "assistant_configurations_updated": result.assistant_configurations_updated,
            "workflows_updated": result.workflows_updated,
            "workflows_skipped": result.workflows_skipped,
        },
    )


@router.get(
    "/admin/llm/status",
    status_code=status.HTTP_200_OK,
    response_model=BaseResponseWithData,
    dependencies=[Depends(admin_access_only)],
)
def get_llm_model_status() -> BaseResponseWithData:
    """
    List platform chat and embedding models with status and display metadata.

    Provider-unavailable models are excluded, while CodeMie-disabled and
    deprecated models remain manageable. Synthetic routers have computed,
    read-only statuses. The catalog is independent of the admin's personal access.
    """
    models = llm_service.get_admin_model_catalog()

    with get_session() as session:
        persisted_rows = LLMModelStatusRepository.get_all(session)

    persisted_by_base_name = {row.base_name: row for row in persisted_rows}

    data = []
    for model_type, model in models:
        item = AdminLLMModelResponse.from_catalog(model, model_type)
        persisted = persisted_by_base_name.get(model.base_name)
        if item.router_type != "switchyard":
            item.status = ModelStatus(persisted.status) if persisted else ModelStatus.ENABLED
            if persisted is not None:
                item.updated_by_name = persisted.updated_by_name
                item.updated_at = persisted.updated_at
        data.append(item.model_dump(mode="json"))

    return BaseResponseWithData(message="LLM model status list retrieved", data=data)


def _llm_model_status_base_names() -> set[str]:
    return {
        model.base_name
        for model in (
            *llm_service.get_all_llm_model_info(),
            *llm_service.get_all_embedding_model_info(),
            *llm_service.get_all_audio_transcription_model_info(),
        )
    }


def _retired_not_settable_error() -> ExtendedHTTPException:
    return ExtendedHTTPException(
        code=status.HTTP_400_BAD_REQUEST,
        message="Status 'retired' cannot be set through the status endpoints",
        details="Use POST /v1/admin/llm/{base_name}/retire, which migrates assets and retires the model atomically.",
    )


def _set_status_under_lock(session: Session, base_name: str, new_status: ModelStatus, admin: User) -> None:
    """Lock the status row, reject a Retired row (read from the DB, not the cache), then set the status."""
    LLMModelStatusRepository.ensure_row(session, base_name)
    row = LLMModelStatusRepository.lock_rows(session, [base_name])[base_name]
    if row.status == ModelStatus.RETIRED.value:
        raise ExtendedHTTPException(
            code=status.HTTP_409_CONFLICT,
            message=f"Model '{base_name}' is retired; its status cannot be changed",
        )
    LLMModelStatusRepository.set_status_locked(session, row, new_status, admin)


@router.put(
    "/admin/llm/{base_name}/status",
    status_code=status.HTTP_200_OK,
    response_model=BaseResponseWithData,
    dependencies=[Depends(admin_access_only)],
)
def update_llm_model_status(
    base_name: str,
    request: LLMModelStatusUpdateRequest,
    admin: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
) -> BaseResponseWithData:
    """
    Set the persisted status override for a single LLM model base name.

    `retired` cannot be set here (use POST /admin/llm/{base_name}/retire), and a retired model's
    status cannot be changed.
    """
    if request.status == ModelStatus.RETIRED:
        raise _retired_not_settable_error()

    if base_name not in _llm_model_status_base_names():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Model '{base_name}' was not found in the current catalog.",
        )

    logger.info(
        f"LLM model status update triggered by admin '{admin.name or admin.id}': "
        f"base_name='{base_name}', status='{request.status.value}'"
    )

    with transactional_session() as session:
        _set_status_under_lock(session, base_name, request.status, admin)

    llm_service.get_model_status_overrides(force_refresh=True)

    return BaseResponseWithData(
        message=f"Successfully updated status for model '{base_name}' to '{request.status.value}'",
        data={"base_name": base_name, "status": request.status.value},
    )


@router.post(
    "/admin/llm/status/bulk",
    status_code=status.HTTP_200_OK,
    response_model=BaseResponseWithData,
    dependencies=[Depends(admin_access_only)],
)
def bulk_update_llm_model_status(
    request: LLMModelStatusBulkUpdateRequest,
    admin: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
) -> BaseResponseWithData:
    """
    Set the persisted status override for multiple LLM model base names in a single call.

    If any item requests `retired`, the whole request is rejected with 400 and nothing is applied.
    Otherwise items are processed in sorted base_name order, each in its own transaction, so a
    failure on one item (including a currently retired model) does not affect the others and
    already committed items stay applied. Per-item results (including errors) are returned in the
    request's order.
    """
    if any(item.status == ModelStatus.RETIRED for item in request.updates):
        raise _retired_not_settable_error()

    logger.info(
        f"Bulk LLM model status update triggered by admin '{admin.name or admin.id}': "
        f"{len(request.updates)} item(s)"
    )

    known_base_names = _llm_model_status_base_names()
    results_by_name: dict[str, dict] = {}
    for item in sorted(request.updates, key=lambda u: u.base_name):
        if item.base_name not in known_base_names:
            results_by_name[item.base_name] = {
                "base_name": item.base_name,
                "status": item.status.value,
                "success": False,
                "error": f"Model '{item.base_name}' was not found in the current catalog.",
            }
            continue
        try:
            with transactional_session() as session:
                _set_status_under_lock(session, item.base_name, item.status, admin)
            results_by_name[item.base_name] = {
                "base_name": item.base_name,
                "status": item.status.value,
                "success": True,
                "error": None,
            }
        except ExtendedHTTPException as e:
            results_by_name[item.base_name] = {
                "base_name": item.base_name,
                "status": item.status.value,
                "success": False,
                "error": e.message,
            }
        except Exception as e:
            logger.error(
                f"Bulk LLM model status update failed for base_name='{item.base_name}': {e}",
                exc_info=True,
            )
            results_by_name[item.base_name] = {
                "base_name": item.base_name,
                "status": item.status.value,
                "success": False,
                "error": "Failed to update status for this model. See server logs for details.",
            }

    results = [results_by_name[item.base_name] for item in request.updates]

    succeeded = sum(1 for r in results if r["success"])
    failed = len(results) - succeeded
    if succeeded:
        llm_service.get_model_status_overrides(force_refresh=True)

    return BaseResponseWithData(
        message=f"Bulk status update complete: {succeeded} succeeded, {failed} failed",
        data={
            "total": len(results),
            "succeeded": succeeded,
            "failed": failed,
            "results": results,
        },
    )


class WorkflowMcpAuditMismatch(BaseModel):
    config_id: str
    json_count: int
    table_count: int


class WorkflowMcpRowsResyncResponse(BaseModel):
    dry_run: bool
    rewritten: int
    unchanged: int
    skipped: int
    audit_pairs: int
    audit_workflows: int
    audit_mismatches: list[WorkflowMcpAuditMismatch]
    ok: bool


@router.post(
    "/admin/workflows/resync-mcp-rows",
    status_code=status.HTTP_200_OK,
    response_model=WorkflowMcpRowsResyncResponse,
    dependencies=[Depends(admin_access_only)],
)
def resync_workflow_mcp_rows(
    dry_run: bool = False,
    admin: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection
) -> WorkflowMcpRowsResyncResponse:
    """
    Rebuild the `workflow_mcp_servers` rows of every stored workflow and audit the table.

    Run once after a rolling deploy, when no pod of the old version is left: old pods save workflows without
    writing the rows. Only workflows whose rows differ from the stored YAML-derived data are rewritten, so a
    repeated call is harmless. With `dry_run=true` nothing is written; `rewritten` is then the number of workflows
    a real run would rewrite.

    `ok` is true when no workflow was skipped and the audit finds no per-config difference between the stored
    workflows and the table. Refused with 409 while another re-sync is running.
    """
    from codemie.service.mcp.workflow_mcp_resync import ResyncAlreadyRunning, run_workflow_mcp_resync

    logger.info(f"Workflow MCP rows re-sync requested by admin '{admin.name or admin.id}' dry_run={dry_run}")
    try:
        report = run_workflow_mcp_resync(dry_run=dry_run)
    except ResyncAlreadyRunning as exc:
        raise ExtendedHTTPException(
            code=status.HTTP_409_CONFLICT,
            message="A workflow MCP rows re-sync is already running",
            help="Wait for it to finish and call again.",
        ) from exc
    result, audit = report.result, report.verification
    return WorkflowMcpRowsResyncResponse(
        dry_run=report.dry_run,
        rewritten=result.rewritten,
        unchanged=result.unchanged,
        skipped=result.skipped,
        audit_pairs=audit.pairs,
        audit_workflows=audit.workflows,
        audit_mismatches=[
            WorkflowMcpAuditMismatch(config_id=c, json_count=j, table_count=t) for c, j, t in audit.mismatches
        ],
        ok=not audit.mismatches and result.skipped == 0,
    )
