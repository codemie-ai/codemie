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

import json
from collections.abc import Iterable
from typing import Any, Optional

NOT_FOUND_MESSAGE = "Not Found"


class ValidationException(ValueError):
    """Raised when request or domain validation fails."""


class MissingPlaceholderVariablesException(ValidationException):
    """Raised when materialization request omits required template variables."""

    def __init__(self, missing_variables: list[str]):
        self.missing_variables = missing_variables
        super().__init__("Required placeholder variables are missing or blank.")


class MaterializationFailedException(ValidationException):
    """Raised when a template cannot be materialized into a valid workflow seed."""


class NotFoundException(Exception):
    """Raised when a requested resource does not exist."""


class UnknownSttModelError(ValueError):
    """Raised when a requested speech-to-text model is unknown or not allowed for the user."""


class ExtendedHTTPException(Exception):
    """
    A custom exception class that extends the built-in Exception class to provide more detailed HTTP error information.

    This class is designed to be used with FastAPI, to provide rich error responses that include not just an error
    code and message, but also optional details and help text.

    Attributes:
        code (int): The HTTP status code associated with this error.
        message (str): A brief, human-readable description of the error.
        details (str, optional): Additional information about the error, such as the specific
                                 reason it occurred or the exact field that caused the issue.
        help (str, optional): Guidance on how to resolve the error or what steps the user should take next.
        expected (bool): True when a 5xx reports a known deployment state rather than a fault. It is logged
                         as a warning without a traceback.
        failures (list[dict], optional): Per-user failures of a bulk request, returned next to the
                                         message so that details keeps its legacy string shape.

    Example:
        raise ExtendedHTTPException(
            code=400,
            message="Invalid input",
            details="The 'email' field must be a valid email address.",
            help="Please check the format of your email and try again."
        )
    """

    def __init__(  # noqa: PLR0913  # flat fields mirror the error payload returned to the client
        self,
        code: int,
        message: str,
        details: str | dict = None,
        help: str = None,
        expected: bool = False,
        failures: list[dict] | None = None,
    ):
        self.code = code
        self.message = message
        self.details = details
        self.help = help
        self.expected = expected
        self.failures = failures


class ServiceAccountBudgetError(ExtendedHTTPException):
    """An error of the service-account budget guard; flows that wrap LLM failures re-raise it unchanged."""

    def __str__(self) -> str:
        return f"{self.message} {self.details}" if self.details else self.message


class ServiceAccountPersonalChargeRejected(ServiceAccountBudgetError):
    """Raised by the service-account budget guard instead of charging a blocked account's personal budget.

    Its own type so a routed chat can drop the one candidate model the guard rejected and keep the funded ones.
    """

    RETRYABLE = False

    def __init__(self, message: str, details: str | None = None):
        super().__init__(code=403, message=message, details=details)


class ServiceAccountBudgetCheckUnavailable(ServiceAccountBudgetError):
    """Raised by the service-account budget guard when it cannot tell whether a personal charge is allowed.

    Its own type so a routed chat can drop only the candidate that needed the check and keep the funded ones.
    """

    def __init__(self, message: str):
        super().__init__(code=503, message=message)


class ModelNotAllowedException(ExtendedHTTPException):
    """Raised when a requested model does not exist in the system.

    For a model that exists but is excluded by a project's allowed_models whitelist,
    use ModelNotWhitelistedException instead.

    Callers MUST provide explicit details.
    """

    def __init__(self, model_name: str, project_id: Optional[str] = None, details: str = ""):
        message = f"Model '{model_name}' is not allowed"
        if project_id:
            message += f" for project '{project_id}'"

        # Require explicit details; do not provide misleading fallback
        if not details:
            raise ValueError("ModelNotAllowedException requires explicit details parameter to distinguish error case")

        super().__init__(code=400, message=message, details=details)


class GitLabOAuthNotConnected(ExtendedHTTPException):
    """Raised when the acting user has no OAuth token row for a GitLab integration.

    Signals that the user must complete OAuth under their own GitLab account before the
    shared integration can be used on their behalf; surfaced to the user as an actionable
    connect prompt rather than a generic failure.
    """

    def __init__(self, setting_id: str = "", details: str = ""):
        super().__init__(
            code=400,
            message="Connect your GitLab account to use this integration.",
            details=details or f"No GitLab OAuth token for the current user on setting '{setting_id}'.",
        )


class TaskException(Exception):
    original_exc: Optional[Any] = None

    def __init__(self, *args: object, **kwargs: dict) -> None:
        self.original_exc = kwargs.pop("original_exc", None)
        super().__init__(*args)


class InterruptedException(Exception):
    def __init__(self, message: str, interrupted_state: str, checkpoint_state: Optional[dict] = None) -> None:
        self.message = message
        self.interrupted_state = interrupted_state
        self.checkpoint_state = checkpoint_state
        super().__init__(message)


class OwnershipLostError(Exception):
    """A guarded execution write was refused: another owner holds a newer recovery generation.

    Deliberately not a ``StaleDataError``: the row still exists, and the writer must stop, not retry.
    """

    RETRYABLE = False

    def __init__(self, execution_id: str, expected_generation: int | None) -> None:
        self.execution_id = execution_id
        self.expected_generation = expected_generation
        super().__init__(
            f"Workflow execution {execution_id} is no longer owned by recovery generation {expected_generation}"
        )


class MCPAuthenticationRequiredException(Exception):
    """Raised when an MCP server requires user authentication before tools can be used.

    Defined here as infrastructure for core to catch. Bridge-layer code
    translates enterprise resolver exceptions into this type before raising
    into the core workflow path.

    The stop leaves the node: the run stops and the step stays next in the checkpoint. RETRYABLE is False so
    the node retry policy does not run the step again.

    Attributes:
        payload: Structured auth context. BaseNode enriches this with
            `node_name` and serializes it into workflow execution output.
    """

    RETRYABLE = False

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        super().__init__(str(payload))


USER_TOKEN_REQUIRED_CAUSE = "user_token_required"  # noqa: S105  # cause code, not a password


def parse_stop_cause(output: str | None) -> str | None:
    """Return the top-level `cause` of a stop payload, or None.

    None means: no output, output that is not a JSON object, or no `cause` key. An MCP stop has no `cause`.
    """
    if not output:
        return None
    try:
        payload = json.loads(output)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    cause = payload.get("cause")
    return cause if isinstance(cause, str) else None


STEP_KIND_PROVIDER_TOOL = "provider_tool"
STEP_KIND_BROKER_EXCHANGE = "broker_exchange"
STEP_KIND_MCP_FORWARD = "mcp_forward"


def user_token_required_payload(step_kind: str) -> dict:
    """Build the stop payload from constants only.

    It never holds a token, a header, a URL or the text of a tool error.
    """
    return {"error": "authentication_required", "cause": USER_TOKEN_REQUIRED_CAUSE, "step_kind": step_kind}


class UserTokenRequiredException(Exception):
    """A recovered run reached a step that needs the user's sign-in token.

    Not a subclass of MCPAuthenticationRequiredException. Both stops leave the node, so the graph stops and keeps
    the step as next. RETRYABLE is False so the node retry policy does not run the step again.
    """

    RETRYABLE = False

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        super().__init__(str(payload))


RUN_STOP_EXCEPTIONS = (MCPAuthenticationRequiredException, UserTokenRequiredException)


class GitLabAuthRequiredException(MCPAuthenticationRequiredException):
    """Raised when a shared GitLab integration is used but the acting user has no token.

    Subclasses MCPAuthenticationRequiredException so it rides the same "authentication
    required" propagation the agent/stream layers already implement (tool assembly raises,
    the run surfaces the payload to the client instead of a swallowed tool error). The
    payload carries a distinct ``error`` value so the client renders a GitLab connect gate.
    """

    def __init__(self, setting_id: str, integration_name: str = "") -> None:
        super().__init__(
            {
                "error": "gitlab_auth_required",
                "setting_id": setting_id,
                "integration_name": integration_name or "GitLab integration",
            }
        )


class JiraAuthRequiredException(MCPAuthenticationRequiredException):
    """Raised when a shared Jira OAuth integration is used but the acting user has no token.

    Mirrors GitLabAuthRequiredException: subclasses MCPAuthenticationRequiredException so it rides
    the existing auth-required propagation, and carries a distinct ``error`` value so the client
    renders a Jira connect gate.
    """

    def __init__(self, setting_id: str, integration_name: str = "") -> None:
        super().__init__(
            {
                "error": "jira_auth_required",
                "setting_id": setting_id,
                "integration_name": integration_name or "Jira integration",
            }
        )


class ConfluenceAuthRequiredException(MCPAuthenticationRequiredException):
    """Raised when a shared Confluence OAuth integration is used but the acting user has no token."""

    def __init__(self, setting_id: str, integration_name: str = "") -> None:
        super().__init__(
            {
                "error": "confluence_auth_required",
                "setting_id": setting_id,
                "integration_name": integration_name or "Confluence integration",
            }
        )


class OAuthConnectRequiredException(MCPAuthenticationRequiredException):
    """Raised when one or more shared per-user OAuth integrations the assistant uses are not
    connected by the acting user.

    Mirrors the MCP ``authentication_required`` aggregate: instead of prompting for one provider at a
    time, all unconnected GitLab/Jira/Confluence integrations are surfaced together so the user can
    connect them in a single step and resend once. Each entry in ``providers`` reuses the
    per-provider ``error`` value (gitlab_auth_required / jira_auth_required / confluence_auth_required)
    so the client can render the existing per-provider connect prompts.
    """

    def __init__(self, providers: list[dict]) -> None:
        super().__init__({"error": "oauth_connect_required", "providers": providers})


class LiteLLMException(Exception):
    """
    Base exception for LiteLLM service errors.

    This exception is raised when LiteLLM API operations fail.
    """

    def __init__(self, message: str, details: Optional[str] = None, original_exc: Optional[Exception] = None):
        self.message = message
        self.details = details
        self.original_exc = original_exc
        super().__init__(message)


class LiteLLMBudgetException(LiteLLMException):
    """
    Exception raised when LiteLLM budget operations fail.

    This includes budget creation, retrieval, or validation errors.
    """

    pass


class LiteLLMCustomerException(LiteLLMException):
    """
    Exception raised when LiteLLM customer operations fail.

    This includes customer creation, retrieval, update, or deletion errors.
    """

    pass


class PlatformToolError(Exception):
    """Base exception for platform tools."""

    def __init__(self, message: str, details: Optional[str] = None):
        self.message = message
        self.details = details
        super().__init__(message)


class UnauthorizedPlatformAccessError(PlatformToolError):
    """Raised when non-admin user attempts to use platform tools."""

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)


class InvalidFilterCombinationError(PlatformToolError):
    """Raised when invalid filter combination is provided."""

    def __init__(self, message: str):
        super().__init__(message)


class ServiceUnavailableError(PlatformToolError):
    """Raised when an enterprise service is not available."""

    def __init__(self, message: str, service_name: str = "Enterprise service"):
        self.service_name = service_name
        details = (
            f"{service_name} is not available. "
            "Please ensure the codemie-enterprise package is installed and properly configured."
        )
        super().__init__(message, details=details)


class WorkflowGenerationError(Exception):
    """Raised by the workflow service layer when generation or refinement fails."""

    def __init__(self, message: str, details: str = None, help: str = None):
        self.message = message
        self.details = details
        self.help = help
        super().__init__(message)


class ModelNotSelectableError(Exception):
    """Raised when a model cannot be selected for new work (deprecated or unavailable)."""

    def __init__(self, base_name: str, reason: str):
        self.base_name = base_name
        self.reason = reason
        super().__init__(f"Model '{base_name}' is not selectable: {reason}")


class TokenLimitExceededException(ValueError):
    """
    Raised when LLM response is truncated due to max_tokens limit during tool calling.

    This exception indicates that the model's output was cut off before completing
    the tool call arguments, making them incomplete and unusable.

    Attributes:
        message (str): Detailed error message with fix instructions
        model (str): The LLM model that hit the token limit
        truncation_reason (str): The API response reason (e.g., 'finish_reason=length')
        turn_messages (list | None): Messages of the run known at the stop, used to tell the
            user what was and was not done (EPMCDME-16835)
        truncated_message (Any | None): The truncated AIMessage itself

    Example:
        raise TokenLimitExceededException(
            "Response truncated. Increase max_output_tokens.",
            model="claude-3-7",
            truncation_reason="finish_reason=length"
        )
    """

    def __init__(
        self,
        message: str,
        model: Optional[str] = None,
        truncation_reason: Optional[str] = None,
        turn_messages: Optional[list] = None,
        truncated_message: Optional[Any] = None,
    ):
        self.message = message
        self.model = model
        self.truncation_reason = truncation_reason
        self.turn_messages = turn_messages
        self.truncated_message = truncated_message
        super().__init__(message)


class StreamAbortedException(Exception):
    """Raised from inside a graph node when the owning stream was closed or
    hedging-cancelled; callers should stop without surfacing a user-facing error."""


class ModelAvailabilityException(ExtendedHTTPException):
    """Base exception for model availability enforcement."""

    pass


class ModelNotWhitelistedException(ModelAvailabilityException):
    """Raised when a model is not in the project's whitelist."""

    def __init__(self, model_id: str, project_name: str, details: str = "", *, cause: str = ""):
        """cause replaces the project wording when something other than the project list refused the model."""
        message = (
            f"Model '{model_id}' {cause}"
            if cause
            else f"Model '{model_id}' is not allowed for project '{project_name}'"
        )
        if not details:
            details = "Model is not in the project's whitelist. Please use available models."
        super().__init__(code=400, message=message, details=details)


class NoAllowedModelException(ModelAvailabilityException):
    """Raised when the source that decides for a cohort-limited user leaves them no usable model."""

    def __init__(
        self,
        source: str,
        *,
        project_name: str = "",
        empty: bool = False,
        unselectable: Iterable[str] = (),
        reason: str = "",
    ):
        """source is "cohort", "project" or "override". unselectable names the models that source allows but that
        cannot be selected for new work (deprecated); reason says why the requested model itself was refused."""
        deprecated = list(unselectable)
        message, action = _no_allowed_model_text(source, project_name, empty, bool(deprecated))
        details = f"{reason}. " if reason else ""
        if deprecated:
            details += f"Deprecated: {capped_names(deprecated)}. "
        super().__init__(code=400, message=message, details=f"{details}{action}")
        self.source = source


def _no_allowed_model_text(source: str, project_name: str, empty: bool, deprecated: bool) -> tuple[str, str]:
    """The message of NoAllowedModelException and who can fix it."""
    if source == "override":
        return (
            f"Your personal models in project '{project_name}' are all deprecated"
            if deprecated
            else f"None of your personal models in project '{project_name}' can be used",
            "Ask a project administrator to update your personal model list.",
        )
    if source == "project":
        why = "its model list is empty" if empty else "every model on its list is disabled or no longer available"
        return (
            f"The models of project '{project_name}' are all deprecated"
            if deprecated
            else f"Project '{project_name}' allows no models: {why}",
            "Ask a project administrator to update the project's model list.",
        )
    if empty:
        # Only the intersection of several cohorts is empty: a cohort without models limits no one.
        return (
            "Your cohorts' model lists have no model in common",
            "Ask an administrator to align the cohorts' model lists.",
        )
    return (
        "Your cohort's models are all deprecated" if deprecated else "None of your cohort's models can be used",
        "Ask an administrator to update your cohort's models.",
    )


def capped_names(names: Iterable[str], limit: int = 5) -> str:
    """The first few names, then how many more: the full list can run to dozens of models."""
    names = list(names)
    shown = ", ".join(names[:limit])
    return f"{shown} and {len(names) - limit} more" if len(names) > limit else shown


class CohortAccessUnavailableException(ModelAvailabilityException):
    """Raised when what decides model access cannot be read: access is undecided, so the call does not run."""

    def __init__(self, what: str = "cohort model lists"):
        super().__init__(
            code=503,
            message="Model access could not be checked",
            details=f"The {what} could not be read. Please try again shortly.",
        )


class NoDefaultModelException(ModelAvailabilityException):
    """Raised when a project has no default model configured."""

    def __init__(self, project_name: str, details: str = ""):
        message = f"Project '{project_name}' has no default model configured"
        if not details:
            details = "Admin must configure a default model for the project."
        super().__init__(code=500, message=message, details=details)


class MaxConsecutiveToolErrorsExceededException(Exception):
    """Raised when AI_AGENT_MAX_CONSECUTIVE_TOOL_ERRORS consecutive tool errors occur in a row.

    Classified by type (AgentErrorClassifier._try_tool_error_limit) as
    ErrorCode.AGENT_TOOL_ERROR_LIMIT, so the message text is free-form and never matched.
    """
