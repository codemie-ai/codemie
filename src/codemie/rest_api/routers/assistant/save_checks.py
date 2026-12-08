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

"""The save-time checks of an assistant create or update that read the row as the save will leave it.

The request validator cannot tell a create from an update, so the per-type requirements (a Codemie assistant's
system prompt and model, a registered kind's config) are enforced here: on the request for a create, on the merged row
for an update. The kind's setting check runs on the same request or merged row.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.exceptions import RequestValidationError

from codemie.rest_api.models.assistant import (
    Assistant,
    AssistantRequest,
    AssistantType,
    RESERVED_CONFIG_FIELDS,
    codemie_requirement_error,
    derive_assistant_type,
)
from codemie.rest_api.security.user import User
from codemie.service.external_agent.kinds import kind_of

# What the save-time checks read off the merged row: the type derivation's inputs and outputs, and the project.
MERGED_FIELDS = (
    "id",
    "type",
    *RESERVED_CONFIG_FIELDS,
    "agent_card",
    "bedrock",
    "bedrock_agentcore_runtime",
    "system_prompt",
    "llm_model_type",
    "tool_permissions",
    "project",
    "toolkits",
    "context",
    "mcp_servers",
    "assistant_ids",
    "skill_ids",
)


def _type_requirement_error(assistant: AssistantRequest | SimpleNamespace) -> str | None:
    """The message refusing a Codemie assistant without prompt or model, or a registered kind missing what it needs."""
    if assistant.type == AssistantType.CODEMIE:
        return codemie_requirement_error(assistant)
    kind = kind_of(assistant)
    if kind is not None and kind.requirement_error is not None:
        return kind.requirement_error(assistant)
    return None


def requirement_violation(error: str) -> RequestValidationError:
    """The 422 a save missing a field its type requires gets, as the request model gives it."""
    return RequestValidationError(
        [{"type": "value_error", "loc": ("body",), "msg": f"Value error, {error}", "input": None}]
    )


def require_type_fields_on_create(request: AssistantRequest) -> None:
    """Refuse a new assistant missing a field its type requires, with the 422 the request model gives."""
    error = _type_requirement_error(request)
    if error:
        raise requirement_violation(error)


def check_kind_settings_on_save(assistant: AssistantRequest | SimpleNamespace, user: User) -> None:
    """For a registered kind with a setting check, its error for a setting the saver may not use in the project.

    Runs whatever ``skip_integration_validation`` says: that flag only skips the toolkit credential check.
    """
    kind = kind_of(assistant)
    if kind is not None and kind.check_settings is not None:
        kind.check_settings(assistant, user, assistant.project)


def merged_update(assistant: Assistant, request: AssistantRequest) -> SimpleNamespace:
    """The fields the save checks read, as the update will leave them; the stored row is not touched.

    The rule of ``Assistant._map_assistant_request``: a field the request sets, else the stored one, then the type
    derivation. A merged row missing a field its type requires gets its 422 here, before anything is saved.
    """
    fields_set = request.model_fields_set
    merged = SimpleNamespace(
        **{field: getattr(request if field in fields_set else assistant, field) for field in MERGED_FIELDS}
    )
    derive_assistant_type(merged, request.type if "type" in fields_set else None)
    error = _type_requirement_error(merged)
    if error:
        raise requirement_violation(error)
    return merged
