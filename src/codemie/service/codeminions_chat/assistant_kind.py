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

"""The CodeMinion assistant kind: what the assistant side does for a CodeMinion, as registry hooks.

Each hook is the CodeMinion branch the assistant side used to carry inline (type derivation, request validation, the
save requirement, the setting check, share and export ids, the IaC fragment), moved here unchanged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from codemie.core.models import ToolCallPolicy
from codemie.rest_api.models.assistant import AssistantType, ToolPermissionsConfig
from codemie.service.codeminions_chat.assistant_settings import check_assistant_codeminion_settings
from codemie.service.external_agent.kinds import ExternalAgentKind
from codemie.service.iac_export.exporters.assistant import (
    CodeMinionPluginSpec,
    CodeMinionRepositorySpec,
    CodeMinionSpec,
)

if TYPE_CHECKING:
    from codemie.rest_api.models.assistant import AssistantRequest

CODEMINION_REQUIRED = "codeminion is required when type is CodeMinion"

_CODEMINION_CLEARED_FIELDS = ("toolkits", "context", "mcp_servers", "assistant_ids", "skill_ids")


def normalize(assistant: Any) -> None:
    """A CodeMinion has no toolkits, context, MCP servers, sub-assistants or skills, an empty system prompt when none
    is given, and ``approve_for_me`` tool calls when no policy is stored."""
    for field in _CODEMINION_CLEARED_FIELDS:
        if getattr(assistant, field):
            setattr(assistant, field, [])
    if assistant.system_prompt is None:
        assistant.system_prompt = ""
    if assistant.tool_permissions is None:
        assistant.tool_permissions = ToolPermissionsConfig(tool_call_policy=ToolCallPolicy.APPROVE_FOR_ME)


def request_check(request: AssistantRequest, fields_set: set[str]) -> None:
    """A CodeMinion request needs a model; a missing description defaults to the empty string."""
    if request.llm_model_type is None:
        raise ValueError("llm_model_type is required when type is CodeMinion")
    if request.description is None:
        # The stored row needs a string (live walk B7: None reached the save as a 500). A derived default, not
        # a client value: an update without a description keeps the stored one.
        request.description = ""
        if "description" not in fields_set:
            request.__pydantic_fields_set__.discard("description")


def requirement_error(assistant: Any) -> str | None:
    """The message refusing a CodeMinion save without a config, else None."""
    if assistant.codeminion is None:
        return CODEMINION_REQUIRED
    return None


def setting_ids(assistant: Any) -> list[str]:
    """The setting ids the CodeMinion config names: ``integrations`` then ``setup_integrations``."""
    codeminion = getattr(assistant, "codeminion", None)
    if codeminion is None:
        return []
    return [*(codeminion.integrations or []), *(codeminion.setup_integrations or [])]


def export_fields(a: Any, names: dict[str, str]) -> dict[str, Any]:
    """The IaC document fields of a CodeMinion: its type and its config with setting ids as integration aliases."""
    config = a.codeminion
    if a.type != AssistantType.CODEMINION or config is None:
        return {}
    setup = config.setup_integrations
    return {
        "type": AssistantType.CODEMINION.value,
        "codeminion": CodeMinionSpec(
            agent=config.agent,
            repositories=[CodeMinionRepositorySpec(**r.model_dump()) for r in config.repositories],
            plugins=[CodeMinionPluginSpec(**p.model_dump()) for p in config.plugins],
            integrations=[names[i] for i in config.integrations],
            setup_integrations=None if setup is None else [names[i] for i in setup],
            setup_script=config.setup_script,
        ),
    }


CODEMINION_KIND = ExternalAgentKind(
    name=AssistantType.CODEMINION.value,
    runs_on=frozenset(),
    reason="codeminion_use_session_api",  # gitleaks:allow - a refusal reason code, not a secret
    publish_refusal="codeminion_not_publishable",  # gitleaks:allow - a refusal reason code, not a secret
    config_field="codeminion",
    normalize=normalize,
    request_check=request_check,
    requirement_error=requirement_error,
    check_settings=check_assistant_codeminion_settings,
    setting_ids=setting_ids,
    export_fields=export_fields,
)
