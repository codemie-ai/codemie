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

"""
MCP Toolkit implementation.

This module provides classes for representing MCP tools and toolkits
for integration with the CodeMie tool system.
"""

import asyncio
import contextvars
import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import suppress
from typing import Any, override
from urllib.parse import quote, urlsplit

from cachetools import TTLCache
from pydantic import BaseModel, ConfigDict, create_model

from codemie_tools.base.artifact_publishing import PublishContext
from codemie_tools.base.base_toolkit import BaseToolkit
from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_tools.base.errors import TruncatedOutputError
from codemie_tools.base.utils import get_encoding

from codemie.agents.utils import sanitize_tool_name
from codemie.configs.config import config
from codemie.configs.logger import logger
from codemie.core.exceptions import RUN_STOP_EXCEPTIONS
from codemie.core.constants import TOOL_TYPE, ToolType
from codemie.repository.repository_factory import FileRepositoryFactory
from codemie.core.json_schema_utils import json_schema_to_model
from codemie.service.artifact_publisher import ArtifactPublisherService
from codemie.service.mcp.client import MCPConnectClient
from codemie.service.mcp.models import (
    MCPListToolsResponse,
    MCPServerConfig,
    MCPToolDefinition,
    MCPToolInvocationResponse,
    MCPExecutionContext,
    MCPToolContentItem,
)

# MIME type to file extension mapping for screenshots
MIME_TO_EXTENSION = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/svg+xml": ".svg",
}


def _passthrough_schema(name: str) -> type[BaseModel]:
    """Zero-field args model that keeps every key the LLM supplies (extra="allow")."""
    return create_model(f"{name.capitalize()}ArgsSchema", __config__=ConfigDict(extra="allow"))


def _typed_extras_schema(name: str, value_schema: dict, base: type[BaseModel] = BaseModel) -> type[BaseModel]:
    """Args model (declared fields of `base`, if any) whose extra keys are kept and validated against `value_schema`."""
    holder = json_schema_to_model({"type": "object", "properties": {"v": value_schema}, "required": ["v"]})
    value_type = holder.model_fields["v"].annotation
    return type(
        f"{name.capitalize()}ArgsSchema",
        (base,),
        {
            "__annotations__": {"__pydantic_extra__": dict[str, value_type]},
            "model_config": ConfigDict(extra="allow"),
        },
    )


def _convert_input_schema(tool_name: str, input_schema: dict) -> type[BaseModel]:
    """Convert a declared inputSchema; a property that cannot be converted is declared as `Any` instead of
    degrading the whole tool, so supported fields keep their declarations, required flags and extra-key checks."""
    try:
        return json_schema_to_model(input_schema, close_undeclared=True)
    except Exception:
        props = input_schema.get("properties")
        if not isinstance(props, dict) or not props:
            raise
        shared = {k: input_schema[k] for k in ("$defs", "definitions") if k in input_schema}
        fixed = {}
        for name, prop in props.items():
            try:
                json_schema_to_model({"type": "object", "properties": {name: prop}, **shared}, close_undeclared=True)
                fixed[name] = prop
            except Exception as e:
                logger.warning(f"Unsupported schema for property '{name}' of MCP tool '{tool_name}', using Any: {e}")
                fixed[name] = {"description": prop.get("description", "")} if isinstance(prop, dict) else {}
        return json_schema_to_model({**input_schema, "properties": fixed}, close_undeclared=True)


class MCPToolExecutionError(Exception):
    """Exception raised when MCP tool execution fails.

    This exception is raised when there is an error during the execution of an MCP tool,
    such as connection failures, invalid responses, or server-side errors. The exception
    message typically includes details about the specific error encountered.
    """

    pass


class MCPTool(CodeMieTool):
    """
    Tool implementation for MCP (Model-Connecting Protocol) tools provided by an MCP server.

    Dynamically created based on tool definitions received from an MCP server.
    Serves as a bridge between CodeMie and external MCP tool functionality.

    Attributes:
        mcp_server_config: Configuration for the MCP server
        mcp_client: Client for communicating with MCP-Connect
        tokens_size_limit: Maximum token size limit for the tool output
    """

    # A workspace script cannot call MCP tools (see script_tool_calls/exclusions.py).

    # Additional attributes for MCP tools
    mcp_server_config: MCPServerConfig
    mcp_client: MCPConnectClient
    # Original tool name as registered on the MCP server. May differ from
    # ``name`` when the server-side name contains characters sanitized for
    # LLM-provider compatibility (e.g. AWS Bedrock only allows [a-z0-9_-]).
    mcp_tool_name: str = ""
    # Configured name of the MCP server this tool was loaded for. Set per load, not per cached
    # toolkit: the toolkit cache key ignores the server name, so one toolkit can serve several names.
    server_name: str | None = None
    # Override tokens_size_limit with the value from config
    tokens_size_limit: int = config.MCP_TOOL_TOKENS_SIZE_LIMIT

    def __init__(
        self,
        name: str,
        description: str,
        mcp_client: MCPConnectClient,
        mcp_server_config: MCPServerConfig,
        args_schema: type[BaseModel],
        mcp_tool_name: str | None = None,
        **kwargs,
    ):
        """
        Initialize an MCP tool.

        Args:
            name: Name of the tool
            description: Description of the tool
            mcp_client: Client for communicating with MCP-Connect
            mcp_server_config: Configuration for the MCP server
            args_schema: Schema for tool arguments
            **kwargs: Additional keyword arguments to pass to parent constructor
        """
        super().__init__(
            name=name,
            description=description,
            mcp_client=mcp_client,
            mcp_server_config=mcp_server_config,
            args_schema=args_schema,
            mcp_tool_name=mcp_tool_name or name,
            **kwargs,
        )

        # Also set as instance attributes for direct access
        self.mcp_client = mcp_client
        self.mcp_server_config = mcp_server_config
        self.mcp_tool_name = mcp_tool_name or name
        if self.metadata is None:
            self.metadata = {}
        self.metadata[TOOL_TYPE] = ToolType.MCP

    def _to_args_and_kwargs(self, tool_input, tool_call_id):
        """LangChain drops all input for zero-field schemas; passthrough must keep it, closed ones must reject it."""
        schema = self.args_schema
        if (
            isinstance(tool_input, dict)
            and isinstance(schema, type)
            and schema.model_config.get("extra") in ("allow", "forbid")
        ):
            return (), self._parse_input(tool_input, tool_call_id)
        return super()._to_args_and_kwargs(tool_input, tool_call_id)

    async def _aexecute_with_context(
        self, execution_context: MCPExecutionContext | None = None, **kwargs
    ) -> MCPToolInvocationResponse:
        """
        Asynchronously execute the MCP tool with optional execution context.

        Args:
            execution_context: Optional execution context for the tool invocation
            **kwargs: Tool arguments specified according to the tool's args_schema

        Returns:
            MCPToolInvocationResponse: Response from the tool invocation

        Raises:
            Exception: If the tool invocation fails or returns an error
        """
        try:
            response = await self.mcp_client.invoke_tool(
                server_config=self.mcp_server_config,
                tool_name=self.mcp_tool_name,
                tool_args=kwargs,
                execution_context=execution_context,  # Pass context to client
            )

            # Check for errors in response
            if response.isError:
                error_messages = [item.text for item in response.content if item.text]  # a link/resource has none
                error_text = "\n".join(error_messages) if error_messages else "Unknown error"
                raise MCPToolExecutionError(f"MCP tool execution failed: {error_text}")

            # Combine text from all content items
            return response

        except Exception as e:
            if isinstance(e, MCPToolExecutionError):
                # Re-raise known error types without modification
                logger.error(str(e))
                raise
            if isinstance(e, RUN_STOP_EXCEPTIONS):
                raise
            error_message = (
                "\n**This is not an AI/Run CodeMie error**.\n"
                "The Error has been thrown in the MCP server.\n"
                "Please check your MCP Server and its configuration.\n"
                "Error executing MCP tool:\n"
                f"{self.name}: {type(e).__name__}: {e}"
            )
            logger.error(error_message)
            # add more details to the error message and reraise the exception
            raise MCPToolExecutionError(error_message) from e

    def execute_with_context(
        self, execution_context: MCPExecutionContext | None = None, **kwargs
    ) -> MCPToolInvocationResponse:
        """
        Execute the MCP tool synchronously with optional execution context.

        Args:
            execution_context: Optional execution context for the tool invocation
            *args: Positional arguments (not used but included for compatibility)
            **kwargs: Keyword arguments passed to the tool

        Returns:
            MCPToolInvocationResponse: The result of the tool execution
        """
        try:
            # If this call is made from within an already running loop,
            # get_running_loop() succeeds.
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if in_running_loop:
            # Offload the coroutine to a separate thread to avoid deadlock.
            # asyncio.run() is safe to call from a thread with no running loop.
            # The worker thread gets a copy of the caller's context: it carries the user token and the recovered flag.
            caller_context = contextvars.copy_context()
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(
                    caller_context.run,
                    lambda: asyncio.run(self._aexecute_with_context(execution_context=execution_context, **kwargs)),
                )
                try:
                    return future.result(timeout=config.MCP_CLIENT_TIMEOUT)
                except FutureTimeoutError as e:
                    timeout_msg = (
                        f"MCP tool '{self.name}' execution timed out after {config.MCP_CLIENT_TIMEOUT} seconds "
                        f"(MCP_CLIENT_TIMEOUT). The MCP server did not respond in time.\n"
                    )
                    logger.error(timeout_msg)
                    raise MCPToolExecutionError(timeout_msg) from e
        else:
            # No loop is running — run the coroutine directly.
            # asyncio.run() has no timeout parameter, so we wrap with asyncio.wait_for()
            # as a defense-in-depth outer boundary. The primary timeout is already
            # enforced by httpx.Timeout(config.MCP_CLIENT_TIMEOUT) inside MCPConnectClient,
            # but anything outside the httpx call (e.g. post-response processing) would
            # otherwise block indefinitely. This makes Case B consistent with Case A,
            # which enforces the same timeout via future.result(timeout=config.MCP_CLIENT_TIMEOUT).
            try:
                return asyncio.run(
                    asyncio.wait_for(
                        self._aexecute_with_context(execution_context=execution_context, **kwargs),
                        timeout=config.MCP_CLIENT_TIMEOUT,
                    )
                )
            except asyncio.TimeoutError as e:
                timeout_msg = (
                    f"MCP tool '{self.name}' execution timed out after {config.MCP_CLIENT_TIMEOUT} seconds "
                    f"(MCP_CLIENT_TIMEOUT). The MCP server did not respond in time.\n"
                )
                logger.error(timeout_msg)
                raise MCPToolExecutionError(timeout_msg) from e

    def execute(self, *args, **kwargs) -> MCPToolInvocationResponse:
        return self.execute_with_context(execution_context=None, **kwargs)

    @override
    def _limit_output_content(self, output: Any) -> Any:
        """
        Limit the size of the output based on token constraints.

        Args:
            output (Any): The content to be processed and potentially truncated.

        Returns:
            Tuple[Any, int]: The (possibly truncated) output and the token count.

        Raises:
            TruncatedOutputError: If the output exceeds the token size limit and throwing errors is enabled.
        """
        if isinstance(output, MCPToolInvocationResponse):
            str_output = output.structured_content_text() or "\n".join(
                str(item) for item in output.content if not item.is_image()
            )
        else:
            str_output = str(output)

        encoding = get_encoding(self.base_llm_model_name)
        tokens = encoding.encode(str_output)
        token_count = len(tokens)

        logger.info(f"{self.name}: Tokens size of potential response: {token_count}")

        if token_count <= self.tokens_size_limit:
            return output, token_count

        # Output exceeds token limit: calculate truncation details
        truncate_ratio = self.tokens_size_limit / token_count
        truncated_data = encoding.decode(tokens[: self.tokens_size_limit])
        truncated_output = (
            f"{self.truncate_message} Ratio limit/used_tokens: {truncate_ratio}. Tool output: {truncated_data}"
        )
        error_message = (
            f"{self.name} output is too long: {token_count} tokens. "
            f"Ratio limit/used_tokens: {truncate_ratio} for output tokens {self.tokens_size_limit}"
        )

        logger.error(error_message)

        if self.throw_truncated_error:
            raise TruncatedOutputError(truncated_output)

        return truncated_output, token_count

    @override
    def _post_process_output_content(self, mcp_tool_output: Any, *args, **kwargs) -> Any:
        if isinstance(mcp_tool_output, MCPToolInvocationResponse) and (
            mcp_tool_output.content or mcp_tool_output.structuredContent is not None
        ):
            execution_context = getattr(self, "_execution_context", None)
            return _convert_mcp_response_to_tool_message(mcp_tool_output, _publish_context(execution_context))
        return super()._post_process_output_content(mcp_tool_output, *args, **kwargs)


class ContextAwareMCPTool(MCPTool):
    def __init__(self, original_tool: MCPTool, context: MCPExecutionContext):
        # Collect additional kwargs from original tool to pass to parent constructor
        kwargs = {}

        # List of BaseTool and CodeMieTool attributes that can be passed as kwargs
        tool_attributes = [
            'return_direct',
            'verbose',
            'callbacks',
            'callback_manager',
            'tags',
            'metadata',
            'handle_tool_error',
            'handle_validation_error',
            'response_format',
            'tokens_size_limit',
            'base_llm_model_name',
            'throw_truncated_error',
            'truncate_message',
        ]

        for attr in tool_attributes:
            if hasattr(original_tool, attr):
                value = getattr(original_tool, attr)
                if value is not None:
                    kwargs[attr] = value

        # Copy all attributes from original tool
        super().__init__(
            name=original_tool.name,
            description=original_tool.description,
            mcp_client=original_tool.mcp_client,
            mcp_server_config=original_tool.mcp_server_config,
            args_schema=original_tool.args_schema,
            mcp_tool_name=original_tool.mcp_tool_name,
            server_name=original_tool.server_name,
            **kwargs,
        )
        self._execution_context = context

    def execute(self, *args, **kwargs):
        return self.execute_with_context(execution_context=self._execution_context, **kwargs)


# One result may fill the user's workspace (artifacts are immutable): same limits as MCP-Connect's explicit export.
MAX_ARTIFACTS_PER_RESULT = 20
MAX_ARTIFACT_BYTES_PER_RESULT = 50 * 1024 * 1024


def _publish_context(execution_context: MCPExecutionContext | None) -> PublishContext:
    """Publish context of an MCP call, owned by the authenticated initiator.

    `execution_context.user_id` is the credential-resolution id, which for a global assistant or
    workflow is the *creator*; owning the file by it would 404 it for the user who produced it. No
    context (a plain MCPTool) gives an empty user, so the publisher stores nothing.
    """
    user_context = getattr(execution_context, "user_context", None)
    # workflow callers pass no turn id (B6 out of scope); for_turn gives one call its own folder
    return PublishContext.for_turn(
        getattr(user_context, "id", None) or "",
        getattr(execution_context, "conversation_id", None),
        getattr(execution_context, "request_uuid", None),
    )


def _convert_image_to_url(item: MCPToolContentItem, publisher: ArtifactPublisherService, ctx: PublishContext) -> None:
    """Publish an image item as `image.<ext>`; on failure the item becomes the reason text (never a data: URL)."""
    if not item.data:
        return
    mime = item.mimeType or "image/png"
    result = publisher.publish(
        ctx, f"image{MIME_TO_EXTENSION.get(mime.lower(), '.png')}", content=item.data, mime=mime, base64_content=True
    )
    if result.ok:
        item.type = "image_url"
        item.image_url = {"url": result.link, "detail": "high"}
    else:
        item.type = "text"
        item.text = result.reason
    item.data = None
    item.mimeType = None


def _convert_resource_to_url(
    item: MCPToolContentItem, publisher: ArtifactPublisherService, ctx: PublishContext
) -> None:
    """Publish an embedded resource with `blob` or `text`; pass an http(s) link on; the rest stays on the server."""
    name = item.file_name()
    resource = item.resource
    if resource and resource.blob is not None:  # blob="" is an empty file: let the publisher say so
        result = publisher.publish(ctx, name, content=resource.blob, mime=resource.mimeType, base64_content=True)
    elif resource and resource.text is not None:
        result = publisher.publish(ctx, name, content=resource.text, mime=resource.mimeType)
    else:
        result = None
    web_link = _web_link(item) if result is None else None
    item.type = "resource_url"
    if web_link:
        item.text = web_link
    elif result is None:
        item.text = f"`{name}` stays on the MCP server and was not delivered"
    elif result.ok:
        item.text = f"[{_md_label(result.name)}]({result.link})"
    else:
        item.text = result.reason
    item.data = item.resource = item.mimeType = None


def _md_label(text: str) -> str:
    """A markdown link label: `[`, `]` and `\\` are escaped so a file name cannot end or splice the link."""
    return re.sub(r"([\\\[\]])", r"\\\1", " ".join(text.split()))


def _web_link(item: MCPToolContentItem) -> str | None:
    """A `resource_link` to an http(s) URL is already reachable by the user: pass it on as a plain markdown link."""
    if item.type != "resource_link" or not item.uri:
        return None
    with suppress(ValueError):  # a malformed server-supplied URI is not a link
        if urlsplit(item.uri).scheme.lower() in ("http", "https"):
            label = _md_label(item.name or "") or _md_label(item.file_name())
            # parentheses and whitespace would end the markdown link target early
            return f"[{label}]({quote(item.uri, safe=":/?#[]@!$&'*+,;=%~")})"
    return None


def _payload_size(item: MCPToolContentItem) -> int | None:
    """Bytes the item would store (decoded size for base64), or None when it stores nothing."""
    resource = item.resource
    if item.type == "image":
        return len(item.data) * 3 // 4 if item.data else None
    if resource and resource.blob is not None:
        return len(resource.blob) * 3 // 4
    if resource and resource.text is not None:
        return len(resource.text.encode())
    return None


def _replace_with_text(item: MCPToolContentItem, item_type: str, text: str) -> None:
    """Turn an item that was not stored into a plain text note, dropping its payload."""
    item.type, item.text = item_type, text
    item.data = item.resource = item.mimeType = None


def _within_caps(size: int, stored_files: int, stored_bytes: int) -> bool:
    return stored_files < MAX_ARTIFACTS_PER_RESULT and stored_bytes + size <= MAX_ARTIFACT_BYTES_PER_RESULT


def _refuse_over_cap(item: MCPToolContentItem) -> None:
    name = "image" if item.type == "image" else item.file_name()
    reason = (
        f"`{name}` was not saved: a result may carry at most {MAX_ARTIFACTS_PER_RESULT} files "
        f"and {MAX_ARTIFACT_BYTES_PER_RESULT // (1024 * 1024)} MiB"
    )
    _replace_with_text(item, "text" if item.type == "image" else "resource_url", reason)


def _refuse_storage_error(item: MCPToolContentItem) -> None:
    name = "image" if item.type == "image" else item.file_name()
    _replace_with_text(item, "resource_url", f"`{name}` could not be saved because of a storage error")


def _post_process_tool_result(tool_result: MCPToolInvocationResponse, ctx: PublishContext) -> MCPToolInvocationResponse:
    """Publish images and resources of an MCP result into the conversation workspace (items change in place)."""
    publisher = None
    stored_files = stored_bytes = 0
    for item in tool_result.content:
        if item.type not in ("image", "resource", "resource_link"):
            continue
        size = _payload_size(item)
        if size is not None:
            if not _within_caps(size, stored_files, stored_bytes):
                _refuse_over_cap(item)
                continue
            stored_files, stored_bytes = stored_files + 1, stored_bytes + size
        try:
            publisher = publisher or ArtifactPublisherService(FileRepositoryFactory.get_current_repository())
        except Exception:
            # publish() never raises; its setup must not lose the rest of the result either
            logger.exception("Could not set up the artifact publisher for an MCP result")
            _refuse_storage_error(item)
            continue
        convert = _convert_image_to_url if item.type == "image" else _convert_resource_to_url
        convert(item, publisher, ctx)
    return tool_result


def _format_content_item(item: MCPToolContentItem) -> str | None:
    """
    Format a single content item for LLM consumption.

    Args:
        item: Content item to format

    Returns:
        Formatted string or None if item should be skipped
    """
    if item.type in ("text", "error"):
        return item.text if item.text else None

    if item.type == "image_url":
        if not item.image_url or "url" not in item.image_url:
            return None
        url = item.image_url["url"]
        if not url.startswith("data:"):
            # Return text + markdown so both LLM and UI can use it:
            return f"Screenshot captured. URL: {url}\n\n![Screenshot]({url})"
        return None

    if item.type == "resource_url":
        return item.text

    # Other content types - serialize as JSON
    item_model = {k: v for k, v in item.model_dump().items() if v is not None}
    return json.dumps(item_model, ensure_ascii=False)


def _convert_mcp_response_to_tool_message(tool_result: MCPToolInvocationResponse, ctx: PublishContext) -> str:
    """
    Convert MCP tool response to text format for LLM.

    Images and embedded resources are published to the conversation workspace (preventing context
    overflow) and replaced with sandbox:// links for UI rendering.

    Args:
        tool_result: MCP tool execution response
        ctx: Who owns the published files, in which conversation and turn

    Returns:
        Formatted text for LLM consumption
    """
    tool_result = _post_process_tool_result(tool_result, ctx)

    text_parts = []
    for item in tool_result.content:
        formatted = _format_content_item(item)
        if formatted:
            text_parts.append(formatted)

    # Servers may return data only in structuredContent (content has no text)
    structured_text = tool_result.structured_content_text()
    if structured_text is not None:
        text_parts.append(structured_text)

    return "\n".join(text_parts)


class MCPToolkit(BaseToolkit):
    """
    Toolkit implementation for MCP (Model-Connecting Protocol) tools from an MCP server.

    Created dynamically based on tool definitions from an MCP server.
    Serves as a collection of related MCP tools that can be used together,
    handling tool creation and management based on server-provided definitions.

    This class bridges between CodeMie and external MCP tool providers by creating
    a consistent interface for tools defined by the MCP server, regardless of their
    underlying implementation details.
    """

    name: str
    description: str
    mcp_client: MCPConnectClient
    mcp_server_config: MCPServerConfig
    tools_definitions: list[MCPToolDefinition]
    tools: list[MCPTool] = []  # Will be populated during initialization
    # Server-side usage instructions from the MCP handshake.
    # Rides on the toolkit so a cached toolkit keeps them for its whole lifetime.
    instructions: str | None = None

    class Config:
        """Pydantic model configuration."""

        arbitrary_types_allowed = True

    def __init__(
        self,
        name: str,
        description: str,
        mcp_client: MCPConnectClient,
        mcp_server_config: MCPServerConfig,
        tools_definitions: list[MCPToolDefinition],
        instructions: str | None = None,
    ):
        """
        Initialize an MCP toolkit.

        Args:
            name: Name of the toolkit
            description: Description of the toolkit
            mcp_client: Client for communicating with MCP-Connect
            mcp_server_config: Configuration for the MCP server
            tools_definitions: List of tool definitions from the MCP server
            instructions: Server-side usage instructions from the MCP handshake,
                or None when the server declares none
        """
        super().__init__(
            name=name,
            description=description,
            mcp_client=mcp_client,
            mcp_server_config=mcp_server_config,
            tools_definitions=tools_definitions,
            instructions=instructions,
        )

        # Create tools based on definitions
        self.tools = self._create_tools()

    def _create_args_schema(self, tool_def: MCPToolDefinition) -> type[BaseModel]:
        """
        Create a Pydantic model for tool arguments based on the tool's input schema.

        Dynamically generates a Pydantic model class that represents the expected
        input structure for a specific MCP tool. This model is used for validation
        and type conversion when the tool is invoked.

        Args:
            tool_def: Tool definition containing input schema with properties and their types

        Returns:
            A dynamically created Pydantic model class for validating the tool's arguments
        """

        input_schema = tool_def.inputSchema
        args_schema = _convert_input_schema(tool_def.name, input_schema) if input_schema else None
        # close_undeclared rejects undeclared keys by name instead of silently dropping them. Converting first
        # keeps composed schemas (allOf, ...) intact; only a field-less model that is not explicitly closed
        # (additionalProperties: false) becomes passthrough.
        value_schema = (input_schema or {}).get("additionalProperties")
        if args_schema is not None and value_schema and isinstance(value_schema, dict):
            return _typed_extras_schema(tool_def.name, value_schema, args_schema)
        if args_schema is None or (not args_schema.model_fields and args_schema.model_config.get("extra") != "forbid"):
            logger.warning(f"MCP tool '{tool_def.name}' declares no input properties, forwarding arguments as-is")
            return _passthrough_schema(tool_def.name)

        return args_schema

    def _create_tools(self) -> list[MCPTool]:
        """
        Create MCP tools based on tool definitions.

        Processes each tool definition to create a corresponding MCPTool instance,
        handling any errors that might occur during tool creation. For each tool,
        it creates an appropriate argument schema and initializes the tool with
        the necessary configuration.

        Returns:
            List of instantiated MCP tools ready for use in the toolkit
        """
        tools = []

        for tool_def in self.tools_definitions:
            try:
                # Create args schema for the tool
                args_schema = self._create_args_schema(tool_def)

                sanitized_name = sanitize_tool_name(tool_def.name)
                if sanitized_name != tool_def.name:
                    logger.debug(
                        f"Sanitized MCP tool name '{tool_def.name}' -> '{sanitized_name}' "
                        f"for LLM-provider compatibility"
                    )

                tool = MCPTool(
                    name=sanitized_name,
                    description=tool_def.description,
                    mcp_client=self.mcp_client,
                    mcp_server_config=self.mcp_server_config,
                    args_schema=args_schema,
                    mcp_tool_name=tool_def.name,
                )
                tools.append(tool)

            except Exception as outer_e:
                try:
                    sanitized_name = sanitize_tool_name(tool_def.name)
                    fallback_schema = _passthrough_schema(sanitized_name)
                    tool = MCPTool(
                        name=sanitized_name,
                        description=tool_def.description,
                        mcp_client=self.mcp_client,
                        mcp_server_config=self.mcp_server_config,
                        args_schema=fallback_schema,
                        mcp_tool_name=tool_def.name,
                    )
                    tools.append(tool)
                    logger.warning(
                        f"Failed to create schema for MCP tool '{tool_def.name}', "
                        f"using fallback schema: {str(outer_e)}",
                        exc_info=outer_e,
                    )
                except Exception as inner_e:
                    logger.error(
                        f"Failed to create MCP tool '{tool_def.name}' even with fallback schema: {str(inner_e)}",
                        exc_info=True,
                    )

        return tools

    def get_tools(self) -> list[MCPTool]:
        """
        Get all tools in this toolkit.

        Provides access to all the MCPTool instances that were created based on
        the tool definitions from the MCP server. These tools can be used to
        interact with the functionality provided by the MCP server.

        Returns:
            List of CodeMieTool instances (specifically MCPTool instances) in this toolkit
        """
        return self.tools

    def get_tool(self, name: str) -> MCPTool | None:
        """
        Get a specific tool by name.

        Provides a convenient way to access a specific tool within the toolkit
        by its name. This is useful when you know which specific tool you need
        rather than working with the complete list of tools.

        Args:
            name: Name of the tool to retrieve, exactly as defined in the MCP server

        Returns:
            The MCPTool instance if a tool with the given name exists in the toolkit, None otherwise
        """
        for tool in self.tools:
            if tool.name == name:
                return tool
        return None

    def get_tools_ui_info(self) -> list[dict[str, Any]]:
        """
        Get UI information for tools in this toolkit.

        Provides a simplified representation of each tool suitable for UI presentation,
        including the tool name, description, and argument schema information. This is
        particularly useful for generating dynamic UI components or documentation for
        the available tools without exposing internal implementation details.

        Returns:
            List of dictionaries containing UI information for each tool, with keys:
            - name: The tool name
            - description: The tool description
            - args_schema: Dictionary of argument names and their types
        """
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "args_schema": dict(tool.args_schema.__annotations__.items())
                if hasattr(tool, "args_schema") and tool.args_schema
                else {},
            }
            for tool in self.tools
        ]

    @classmethod
    def get_toolkit(cls, *args, **kwargs):
        """
        Get this toolkit instance.

        This method overrides the base class method but always raises an exception
        because MCPToolkit instances should be created through the MCPToolkitService
        rather than directly.

        Returns:
            Never returns

        Raises:
            RuntimeError: Always raised to indicate that MCPToolkitService must be used instead
        """
        raise RuntimeError(
            "MCPToolkit instances cannot be created directly using get_toolkit. "
            "Please use MCPToolkitService to create and retrieve MCP toolkits."
        )


class MCPToolkitFactory:
    """
    Factory class for creating and managing MCP toolkits.

    Handles caching of toolkits for performance and provides methods
    for creating and retrieving toolkits. The caching mechanism uses both
    a size limit (LRU policy) and time-based expiration to ensure optimal
    resource usage while maintaining responsiveness.
    """

    def __init__(self, mcp_client: MCPConnectClient, cache_size: int = None, cache_expiry_seconds: int = None):
        """
        Initialize the factory.

        Args:
            mcp_client: Client for communicating with MCP-Connect
            cache_size: Maximum number of toolkits to cache (defaults to config value)
            cache_expiry_seconds: Time in seconds after which cached toolkits expire (defaults to config value)
        """
        self.mcp_client = mcp_client

        # Use provided values or fallback to config values
        _cache_size = cache_size if cache_size is not None else config.MCP_TOOLKIT_FACTORY_CACHE_SIZE
        _cache_ttl = cache_expiry_seconds if cache_expiry_seconds is not None else config.MCP_TOOLKIT_FACTORY_CACHE_TTL

        # Initialize cache using cachetools' TTLCache
        # TTLCache combines LRU eviction policy with time-based expiration
        self._toolkit_cache = TTLCache(maxsize=_cache_size, ttl=_cache_ttl)

    async def create_toolkit(
        self,
        server_config: MCPServerConfig,
        toolkit_name: str | None = None,
        toolkit_description: str | None = None,
        tools_tokens_size_limit: int | None = None,
        use_cache: bool = True,
        execution_context: MCPExecutionContext | None = None,
    ) -> MCPToolkit:
        """
        Create an MCP toolkit for a given server configuration.

        Args:
            server_config: Configuration for the MCP server
            toolkit_name: Optional custom name for the toolkit
            toolkit_description: Optional custom description for the toolkit
            tools_tokens_size_limit: Optional token size limit for tools
            use_cache: Whether to use cached toolkits
            execution_context: Optional execution context with user, assistant, and workflow info

        Returns:
            An MCPToolkit instance

        Raises:
            Exception: If unable to retrieve tools from the MCP server
        """
        cache_key = None
        if use_cache:
            # Generate a cache key for this server configuration
            cache_key = self._generate_cache_key(server_config)

            # Check if we already have a cached toolkit for this configuration
            try:
                cached_toolkit = self._toolkit_cache[cache_key]
                return cached_toolkit
            except KeyError:
                # Not in cache or expired, continue to create a new toolkit
                pass

        try:
            # Get tool definitions from the MCP server; guard against indefinite hang on slow startup.
            tools_response = await self._list_tools_with_init_timeout(server_config, execution_context)
            tool_definitions = tools_response.tools

            # Generate toolkit name and description if not provided
            name = toolkit_name or f"MCP Toolkit ({server_config.command})"
            description = (
                toolkit_description
                or f"Tools provided by MCP server: {server_config.command} {' '.join(server_config.args)}"
            )

            # Create the toolkit
            toolkit = MCPToolkit(
                name=name,
                description=description,
                mcp_client=self.mcp_client,
                mcp_server_config=server_config,
                tools_definitions=tool_definitions,
                instructions=tools_response.instructions,
            )

            if tools_tokens_size_limit:
                for tool in toolkit.get_tools():
                    if hasattr(tool, 'tokens_size_limit'):
                        tool.tokens_size_limit = tools_tokens_size_limit

            # Cache the toolkit
            if use_cache:
                self._toolkit_cache[cache_key] = toolkit

            return toolkit

        except asyncio.TimeoutError:
            # _list_tools_with_init_timeout already logged the actionable message.
            raise
        except Exception as e:
            logger.error(f"Failed to create MCP toolkit: {str(e)}")
            raise

    async def _list_tools_with_init_timeout(
        self,
        server_config: MCPServerConfig,
        execution_context: MCPExecutionContext | None,
    ) -> MCPListToolsResponse:
        """
        Fetch tool definitions from the MCP server, bounding the wait so a slow-starting
        server cannot hang toolkit creation indefinitely.

        Returns the whole response rather than just the tools, so the server's
        handshake instructions survive the call.

        Raises:
            asyncio.TimeoutError: If the server does not initialize within MCP_SERVER_INIT_TIMEOUT.
        """
        try:
            return await asyncio.wait_for(
                self.mcp_client.list_tools_with_instructions(server_config, execution_context),
                timeout=config.MCP_SERVER_INIT_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.error(
                f"MCP server '{server_config.command or server_config.url}' did not initialize "
                f"within {config.MCP_SERVER_INIT_TIMEOUT}s (MCP_SERVER_INIT_TIMEOUT). "
                f"Increase MCP_SERVER_INIT_TIMEOUT if the server needs more startup time."
            )
            raise

    def get_toolkit(self, server_config: MCPServerConfig) -> MCPToolkit | None:
        """
        Get a cached toolkit for a server configuration if available.

        Args:
            server_config: Configuration for the MCP server

        Returns:
            Cached toolkit if available, None otherwise
        """
        cache_key = self._generate_cache_key(server_config)
        try:
            return self._toolkit_cache[cache_key]
        except KeyError:
            return None

    @staticmethod
    def _generate_cache_key(server_config: MCPServerConfig) -> str:
        """
        Generate a cache key for a server configuration using a SHA-256 hash.

        This method creates a deterministic but compact hash from the server configuration,
        ensuring that even very large configurations result in a reasonably sized cache key.
        The hash is generated from a JSON representation of the server config's command, args,
        and environment variables, ensuring that any change to these values will result in
        a different cache key.

        Args:
            server_config: Configuration for the MCP server containing command, args, and env vars

        Returns:
            A string hash (hexadecimal SHA-256) that uniquely identifies the server configuration
        """
        # Create a dictionary with all relevant configuration parts.
        # Every credential-bearing field must be included: per-user integration creds land in
        # `env`, but remote-server creds and the resolved user token land in `headers` /
        # `auth_token` / `auth_config`. Omitting those made two effective configs that differ
        # only by headers/auth share one cache entry — leaking one user's toolkit to another and
        # returning a stale integration after a user reset their selection to "None".
        config_dict = {
            "command": server_config.url if server_config.url else server_config.command,
            "args": server_config.args,
            "env": server_config.env,
            "headers": getattr(server_config, "headers", None),
            "auth_token": getattr(server_config, "auth_token", None),
            "auth_config": getattr(server_config, "auth_config", None),
            "bucket_key": getattr(server_config, "bucket_key", None),
            # Cached tools invoke with this config, and the client gates user_context on it —
            # an opted-out assistant must never reuse an opted-in toolkit (EPMCDME-14984).
            "allow_user_context": getattr(server_config, "allow_user_context", None),
        }

        # Convert to a stable JSON string (sorted keys for determinism)
        config_json = json.dumps(config_dict, sort_keys=True, default=str)

        # Generate SHA-256 hash and return the hexadecimal representation
        hash_obj = hashlib.sha256(config_json.encode())
        return hash_obj.hexdigest()

    def clear_cache(self):
        """Clear the toolkit cache.

        Removes all cached toolkits, forcing new requests to create fresh toolkit instances.
        This is useful when you want to ensure that all subsequent toolkit requests fetch
        the latest tool definitions from MCP servers, or when memory usage needs to be reduced.
        """
        self._toolkit_cache.clear()

    def remove_toolkit_from_cache(self, server_config: MCPServerConfig):
        """
        Remove a specific toolkit from the cache.

        This method invalidates the cached toolkit for a specific server configuration,
        ensuring the next request for this configuration will create a fresh toolkit.
        Useful when you know a server's tool definitions have changed.

        Args:
            server_config: Configuration for the MCP server whose toolkit should be removed
        """
        cache_key = self._generate_cache_key(server_config)
        with suppress(KeyError):
            del self._toolkit_cache[cache_key]
