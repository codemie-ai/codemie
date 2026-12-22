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

from typing import Final

from codemie_acs.service.registry.entries import FieldProjection
from codemie_acs.vocabulary import ObjectType, Verb

_MCP_CONNECTION: Final = ("config", "command", "arguments", "mcp_connect_url")
_WORKFLOW_PATHS: Final = (
    "assistants[].system_prompt",
    "custom_nodes[].system_prompt",
    *(f"assistants[].mcp_servers[].{field}" for field in _MCP_CONNECTION),
    *(f"tools[].mcp_server.{field}" for field in _MCP_CONNECTION),
)
_WORKFLOW_TEXTS: Final = ("", "yaml_config#", "yaml_config_history[].yaml_config#")
_HOSTED_MANAGER_FIELDS: Final = (
    "selected_version_id",
    "active_version_id",
    "lifecycle_state",
    "revision",
    "etag",
    "created_at",
    "can_download_live",
    "requested_configuration",
)


def _field(object_type: ObjectType, field: str, verb: Verb) -> FieldProjection:
    return FieldProjection(object_type, field, verb, update_operation=f"{object_type.value}.update")


PROJECTIONS: Final[tuple[FieldProjection, ...]] = (
    FieldProjection(ObjectType.ASSISTANT, "system_prompt", Verb.EDIT, "assistant:update:system-prompt"),
    _field(ObjectType.ASSISTANT, "system_prompt_history", Verb.EDIT),
    _field(ObjectType.ASSISTANT, "versions[].system_prompt", Verb.EDIT),
    *(_field(ObjectType.ASSISTANT, f"mcp_servers[].{field}", Verb.EDIT) for field in _MCP_CONNECTION),
    _field(ObjectType.WORKFLOW, "supervisor_prompt", Verb.EDIT),
    *(_field(ObjectType.WORKFLOW, text + path, Verb.EDIT) for text in _WORKFLOW_TEXTS for path in _WORKFLOW_PATHS),
    _field(ObjectType.WORKFLOW, "states[].task", Verb.VIEW),
    _field(ObjectType.INTEGRATION, "alias", Verb.VIEW),
    _field(ObjectType.INTEGRATION, "credential_type", Verb.VIEW),
    _field(ObjectType.INTEGRATION, "credential_values[key=url]", Verb.VIEW),
    _field(ObjectType.INTEGRATION, "credential_values[key=username]", Verb.VIEW),
    _field(ObjectType.INTEGRATION, "user_id", Verb.VIEW),
    _field(ObjectType.INTEGRATION, "created_by", Verb.VIEW),
    *(_field(ObjectType.SKILL, f"mcp_servers[].{field}", Verb.EDIT) for field in _MCP_CONNECTION),
    _field(ObjectType.SKILL, "content", Verb.VIEW),
    _field(ObjectType.SKILL, "companion_files", Verb.VIEW),
    _field(ObjectType.SKILL, "toolkits", Verb.VIEW),
    _field(ObjectType.SKILL, "mcp_servers", Verb.VIEW),
    FieldProjection(ObjectType.CONVERSATION, "history", Verb.VIEW, update_operation="conversation.edit-history"),
    *(_field(ObjectType.HOSTED_APPLICATION, field, Verb.EDIT) for field in _HOSTED_MANAGER_FIELDS),
)
