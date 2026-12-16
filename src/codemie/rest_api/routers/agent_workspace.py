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

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Optional

import base64
from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from fastapi.routing import APIRoute
from starlette import status

from codemie.configs import config, logger
from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.rest_api.models.agent_workspace import (
    AgentWorkspaceResponse,
    CreateAgentWorkspaceRequest,
    ExecuteWorkspaceScriptRequest,
    ExecuteWorkspaceScriptResponse,
    UpsertWorkspaceFileRequest,
    WorkspaceDeleteFileResponse,
    WorkspaceEditFileRequest,
    WorkspaceEditFileResponse,
    WorkspaceFileContentResponse,
    WorkspaceFileItemResponse,
    WorkspaceGrepResponse,
)
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.conversation.turn_senders import OLD_RUNTIME_REFUSAL
from codemie.service.agent_workspace_service import AgentWorkspaceService
from codemie.service.workspace_archive import WorkspaceArchiveFailedError, WorkspaceArchiveTooLargeError
from codemie.service.workspace_source import PANEL_FILES_RESTART_MSG, SandboxFilesUnsupported, WorkspaceFileRefused

router = APIRouter(
    tags=["Agent Workspace"],
    prefix="/v1",
    dependencies=[],
)

workspace_service = AgentWorkspaceService()


def _refusal_help(details: Any) -> str:
    """The hint that fits the refusal's reason, so a refused delete is not told to shrink a file."""
    details = details if isinstance(details, dict) else {}
    if details.get("refusal") == "delete_not_allowed":
        return "Ask the minion to remove the file in its sandbox; it then leaves the panel."
    if details.get("reason") == "size_limit":
        return "Upload a smaller file, or split it, then try again."
    return "Check the file and try again, or remove it from the sandbox."


def _as_http_error(exception: Exception) -> ExtendedHTTPException:
    if isinstance(exception, SandboxFilesUnsupported):
        return ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message=PANEL_FILES_RESTART_MSG,
            details={"reason": "unsupported", "refusal": OLD_RUNTIME_REFUSAL},
            help="Restart the session, then try again.",
        )
    if isinstance(exception, WorkspaceFileRefused):
        # Every refusal of a file is a 422 whose details name the reason (EPMCDME-18557, decision 3)
        return ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message=str(exception),
            details=exception.details,
            help=_refusal_help(exception.details),
        )
    if isinstance(exception, ValidationException):
        return ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message="Invalid workspace request",
            details=str(exception),
            help="Please verify workspace identifiers and file paths, then try again.",
        )

    return ExtendedHTTPException(
        code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        message="Workspace request failed",
        details=str(exception),
        help="Please try again later. If the problem persists, contact the administrator.",
    )


def _archive_http_error(exception: Exception) -> ExtendedHTTPException:
    """Map an archive failure to an HTTP error; only the typed, client-safe messages reach the response."""
    if isinstance(exception, ValidationException):
        return _as_http_error(exception)
    if isinstance(exception, WorkspaceArchiveTooLargeError):
        return ExtendedHTTPException(
            code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            message="Workspace archive is too large",
            details=str(exception),
            help="Download individual files instead.",
        )
    if isinstance(exception, WorkspaceArchiveFailedError):
        details = str(exception)
    else:
        logger.error(f"Workspace archive failed unexpectedly: {type(exception).__name__}: {exception}")
        details = "Workspace archive could not be created"
    return ExtendedHTTPException(
        code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        message="Workspace request failed",
        details=details,
        help="Please try again later. If the problem persists, contact the administrator.",
    )


@router.post(
    "/workspaces",
    response_model=AgentWorkspaceResponse,
    dependencies=[Depends(authenticate)],
)
def create_workspace(
    request: CreateAgentWorkspaceRequest, user: User = Depends(authenticate)
) -> AgentWorkspaceResponse:
    try:
        return workspace_service.create_workspace(request, user)
    except Exception as exception:
        raise _as_http_error(exception) from exception


_MULTIPART_OVERHEAD_BYTES = 1024 * 1024  # the boundaries and the form fields around the file in the request body


class _UploadSizeLimitedRoute(APIRoute):
    """Refuses an upload whose declared size is over the limit before the body is read: FastAPI parses and spools a
    multipart body before the endpoint runs, so a check inside the endpoint comes after the bytes are stored."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def limited(request: Request) -> Response:
            declared = request.headers.get("content-length", "")
            limit = config.FILES_STORAGE_MAX_UPLOAD_SIZE
            if declared.isdigit() and int(declared) > limit + _MULTIPART_OVERHEAD_BYTES:
                raise _as_http_error(
                    WorkspaceFileRefused(
                        f"The upload is over the {limit}-byte limit",
                        {"reason": "size_limit", "limit_bytes": limit},
                    )
                )
            return await handler(request)

        return limited


@router.get(
    "/workspaces",
    response_model=list[AgentWorkspaceResponse],
    dependencies=[Depends(authenticate)],
)
def list_workspaces(user: User = Depends(authenticate)) -> list[AgentWorkspaceResponse]:
    try:
        return workspace_service.list_workspaces(user)
    except Exception as exception:
        raise _as_http_error(exception) from exception


@router.get(
    "/workspaces/conversations/{conversation_id}",
    response_model=AgentWorkspaceResponse,
    dependencies=[Depends(authenticate)],
)
def get_workspace_by_conversation(conversation_id: str, user: User = Depends(authenticate)) -> AgentWorkspaceResponse:
    try:
        return workspace_service.get_workspace_by_conversation(conversation_id, user)
    except Exception as exception:
        raise _as_http_error(exception) from exception


@router.get(
    "/workspaces/{workspace_id}/files",
    response_model=list[WorkspaceFileItemResponse],
    dependencies=[Depends(authenticate)],
)
def list_workspace_files(
    workspace_id: str,
    glob: Optional[str] = Query(default=None),
    user: User = Depends(authenticate),
) -> list[WorkspaceFileItemResponse]:
    try:
        return workspace_service.list_files(workspace_id, user, glob=glob)
    except Exception as exception:
        raise _as_http_error(exception) from exception


def upload_workspace_file(
    workspace_id: str,
    file: Annotated[UploadFile, File(description="The file to upload into the workspace")],
    user: Annotated[User, Depends(authenticate)],
    file_path: Annotated[
        str | None,
        Form(description="Workspace-relative path of the file; defaults to the upload's filename"),
    ] = None,
) -> WorkspaceFileItemResponse:
    try:
        target = file_path or file.filename
        if not target:
            raise ValidationException("file_path is required when the upload has no filename")
        # One byte past the limit is read, so an oversize upload is detected without reading all of it
        data = file.file.read(config.FILES_STORAGE_MAX_UPLOAD_SIZE + 1)
        return workspace_service.panel_upload_file(workspace_id, target, data, user)
    except Exception as exception:
        raise _as_http_error(exception) from exception


router.add_api_route(
    "/workspaces/{workspace_id}/files",
    upload_workspace_file,
    methods=["POST"],
    route_class_override=_UploadSizeLimitedRoute,
)


@router.put(
    "/workspaces/{workspace_id}/files",
    response_model=WorkspaceFileItemResponse,
    dependencies=[Depends(authenticate)],
)
def upsert_workspace_file(
    workspace_id: str,
    request: UpsertWorkspaceFileRequest,
    user: User = Depends(authenticate),
) -> WorkspaceFileItemResponse:
    try:
        return workspace_service.panel_upsert_text_file(workspace_id, request.file_path, request.content, user)
    except Exception as exception:
        raise _as_http_error(exception) from exception


@router.get(
    "/workspaces/{workspace_id}/files/content",
    response_model=WorkspaceFileContentResponse,
    dependencies=[Depends(authenticate)],
)
def get_workspace_file_content(
    workspace_id: str,
    file_path: str = Query(...),
    user: User = Depends(authenticate),
) -> WorkspaceFileContentResponse:
    try:
        file_content = workspace_service.get_file_content(workspace_id, file_path, user)
        content_encoding: str | None = None
        if file_content.is_binary:
            mime_type = (file_content.mime_type or "").lower()
            is_image = mime_type.startswith("image/")
            if is_image:
                raw = (
                    file_content.content
                    if isinstance(file_content.content, bytes)
                    else str(file_content.content).encode("utf-8", errors="replace")
                )
                content: str | None = base64.b64encode(raw).decode("ascii")
                content_encoding = "base64"
            else:
                content = None
        else:
            content = file_content.content if isinstance(file_content.content, str) else str(file_content.content)

        return WorkspaceFileContentResponse(
            path=file_content.path,
            mime_type=file_content.mime_type,
            checksum=file_content.checksum,
            size=file_content.size,
            version=file_content.version,
            is_binary=file_content.is_binary,
            content=content,
            content_encoding=content_encoding,
        )
    except Exception as exception:
        raise _as_http_error(exception) from exception


@router.get("/workspaces/{workspace_id}/files/download", dependencies=[Depends(authenticate)])
def download_workspace_file(
    workspace_id: str,
    file_path: str = Query(...),
    user: User = Depends(authenticate),
):
    try:
        file_object = workspace_service.download_file(workspace_id, file_path, user)
        download_name = PurePosixPath(file_path).name
        return Response(
            content=file_object.content,
            media_type=file_object.mime_type,
            headers={"Content-Disposition": f'attachment; filename="{download_name}"'},
        )
    except Exception as exception:
        raise _as_http_error(exception) from exception


@router.get("/workspaces/{workspace_id}/files/download-all", dependencies=[Depends(authenticate)])
def download_all_workspace_files(
    workspace_id: str,
    user: User = Depends(authenticate),  # noqa: B008 - FastAPI dependency injection, same as sibling routes
) -> Response:
    try:
        archive = workspace_service.build_workspace_archive(workspace_id, user)
    except Exception as exception:
        raise _archive_http_error(exception) from exception
    headers = {"Content-Disposition": f'attachment; filename="{archive.filename}"'}
    if archive.skipped_paths:
        headers["X-Workspace-Skipped-Count"] = str(len(archive.skipped_paths))
    return Response(content=archive.content, media_type="application/zip", headers=headers)


@router.post(
    "/workspaces/{workspace_id}/files/edit",
    response_model=WorkspaceEditFileResponse,
    dependencies=[Depends(authenticate)],
)
def edit_workspace_file(
    workspace_id: str,
    request: WorkspaceEditFileRequest,
    user: User = Depends(authenticate),
) -> WorkspaceEditFileResponse:
    try:
        return workspace_service.edit_file(
            workspace_id=workspace_id,
            file_path=request.file_path,
            old_string=request.old_string,
            new_string=request.new_string,
            replace_all=request.replace_all,
            user=user,
        )
    except Exception as exception:
        raise _as_http_error(exception) from exception


@router.delete(
    "/workspaces/{workspace_id}/files",
    response_model=WorkspaceDeleteFileResponse,
    dependencies=[Depends(authenticate)],
)
def delete_workspace_file(
    workspace_id: str,
    file_path: str = Query(...),
    user: User = Depends(authenticate),
) -> WorkspaceDeleteFileResponse:
    try:
        return workspace_service.panel_delete_file(workspace_id, file_path, user)
    except Exception as exception:
        raise _as_http_error(exception) from exception


@router.get(
    "/workspaces/{workspace_id}/files/grep",
    response_model=WorkspaceGrepResponse,
    dependencies=[Depends(authenticate)],
)
def grep_workspace_files(
    workspace_id: str,
    query: str = Query(...),
    glob: Optional[str] = Query(default=None),
    user: User = Depends(authenticate),
) -> WorkspaceGrepResponse:
    try:
        matches = workspace_service.grep_files(workspace_id, query, user, glob=glob)
        return WorkspaceGrepResponse(matches=matches)
    except Exception as exception:
        raise _as_http_error(exception) from exception


@router.post(
    "/workspaces/{workspace_id}/execute",
    response_model=ExecuteWorkspaceScriptResponse,
    dependencies=[Depends(authenticate)],
)
def execute_workspace_script(
    workspace_id: str,
    request: ExecuteWorkspaceScriptRequest,
    user: User = Depends(authenticate),
) -> ExecuteWorkspaceScriptResponse:
    try:
        return workspace_service.execute_workspace_script(
            workspace_id=workspace_id,
            script_path=request.script_path,
            user=user,
            export_files=request.export_files,
        )
    except Exception as exception:
        raise _as_http_error(exception) from exception
