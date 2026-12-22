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

import re

from codemie_acs.service.registry import field_updates
from codemie_acs.service.registry.projections import PROJECTIONS
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, OperationVerb

A, W, INTEGRATION, S, C, H = (
    ObjectType.ASSISTANT,
    ObjectType.WORKFLOW,
    ObjectType.INTEGRATION,
    ObjectType.SKILL,
    ObjectType.CONVERSATION,
    ObjectType.HOSTED_APPLICATION,
)
EDIT, VIEW = OperationVerb.EDIT, OperationVerb.VIEW
EXPECTED = [
    (A, "system_prompt", EDIT, "assistant:update:system-prompt"),
    (A, "system_prompt_history", EDIT, None),
    (A, "versions[].system_prompt", EDIT, None),
    (A, "mcp_servers[].config", EDIT, None),
    (A, "mcp_servers[].command", EDIT, None),
    (A, "mcp_servers[].arguments", EDIT, None),
    (A, "mcp_servers[].mcp_connect_url", EDIT, None),
    (W, "supervisor_prompt", EDIT, None),
    (W, "assistants[].system_prompt", EDIT, None),
    (W, "custom_nodes[].system_prompt", EDIT, None),
    (W, "assistants[].mcp_servers[].config", EDIT, None),
    (W, "assistants[].mcp_servers[].command", EDIT, None),
    (W, "assistants[].mcp_servers[].arguments", EDIT, None),
    (W, "assistants[].mcp_servers[].mcp_connect_url", EDIT, None),
    (W, "tools[].mcp_server.config", EDIT, None),
    (W, "tools[].mcp_server.command", EDIT, None),
    (W, "tools[].mcp_server.arguments", EDIT, None),
    (W, "tools[].mcp_server.mcp_connect_url", EDIT, None),
    (W, "yaml_config#assistants[].system_prompt", EDIT, None),
    (W, "yaml_config#custom_nodes[].system_prompt", EDIT, None),
    (W, "yaml_config#assistants[].mcp_servers[].config", EDIT, None),
    (W, "yaml_config#assistants[].mcp_servers[].command", EDIT, None),
    (W, "yaml_config#assistants[].mcp_servers[].arguments", EDIT, None),
    (W, "yaml_config#assistants[].mcp_servers[].mcp_connect_url", EDIT, None),
    (W, "yaml_config#tools[].mcp_server.config", EDIT, None),
    (W, "yaml_config#tools[].mcp_server.command", EDIT, None),
    (W, "yaml_config#tools[].mcp_server.arguments", EDIT, None),
    (W, "yaml_config#tools[].mcp_server.mcp_connect_url", EDIT, None),
    (W, "yaml_config_history[].yaml_config#assistants[].system_prompt", EDIT, None),
    (W, "yaml_config_history[].yaml_config#custom_nodes[].system_prompt", EDIT, None),
    (W, "yaml_config_history[].yaml_config#assistants[].mcp_servers[].config", EDIT, None),
    (W, "yaml_config_history[].yaml_config#assistants[].mcp_servers[].command", EDIT, None),
    (W, "yaml_config_history[].yaml_config#assistants[].mcp_servers[].arguments", EDIT, None),
    (W, "yaml_config_history[].yaml_config#assistants[].mcp_servers[].mcp_connect_url", EDIT, None),
    (W, "yaml_config_history[].yaml_config#tools[].mcp_server.config", EDIT, None),
    (W, "yaml_config_history[].yaml_config#tools[].mcp_server.command", EDIT, None),
    (W, "yaml_config_history[].yaml_config#tools[].mcp_server.arguments", EDIT, None),
    (W, "yaml_config_history[].yaml_config#tools[].mcp_server.mcp_connect_url", EDIT, None),
    (W, "states[].task", VIEW, None),
    (INTEGRATION, "alias", VIEW, None),
    (INTEGRATION, "credential_type", VIEW, None),
    (INTEGRATION, "credential_values[key=url]", VIEW, None),
    (INTEGRATION, "credential_values[key=username]", VIEW, None),
    (INTEGRATION, "user_id", VIEW, None),
    (INTEGRATION, "created_by", VIEW, None),
    (S, "mcp_servers[].config", EDIT, None),
    (S, "mcp_servers[].command", EDIT, None),
    (S, "mcp_servers[].arguments", EDIT, None),
    (S, "mcp_servers[].mcp_connect_url", EDIT, None),
    (S, "content", VIEW, None),
    (S, "companion_files", VIEW, None),
    (S, "toolkits", VIEW, None),
    (S, "mcp_servers", VIEW, None),
    (C, "history", VIEW, None),
    (H, "selected_version_id", EDIT, None),
    (H, "active_version_id", EDIT, None),
    (H, "lifecycle_state", EDIT, None),
    (H, "revision", EDIT, None),
    (H, "etag", EDIT, None),
    (H, "created_at", EDIT, None),
    (H, "can_download_live", EDIT, None),
    (H, "requested_configuration", EDIT, None),
]
SECRET_WORDS = re.compile(r"token|otp|password|secret|api_key|hide_tool_outputs|thought|tool_output", re.IGNORECASE)


def test_the_projections_are_exactly_the_section_rows_in_order():
    assert [(entry.type, entry.field, entry.verb, entry.update_permission) for entry in PROJECTIONS] == EXPECTED


def test_no_projection_names_a_credential_a_token_or_a_hidden_tool_output():
    credentials = [entry.field for entry in PROJECTIONS if entry.field.startswith("credential_values")]

    assert credentials == ["credential_values[key=url]", "credential_values[key=username]"]
    assert [entry.field for entry in PROJECTIONS if SECRET_WORDS.search(entry.field)] == []


def test_the_shipped_registry_holds_the_projections():
    assert SHIPPED_REGISTRY.projections == PROJECTIONS


def test_every_projection_names_the_update_operation_that_decides_its_edit_right():
    named = {
        (entry.type, entry.field): operation
        for object_type in {entry.type for entry in PROJECTIONS}
        for entry, operation in field_updates(object_type)
    }

    assert named[(A, "system_prompt")] == "assistant.update.system-prompt"
    assert {operation for key, operation in named.items() if key[0] is A and key[1] != "system_prompt"} == {
        "assistant.update"
    }
    assert {operation for key, operation in named.items() if key[0] is W} == {"workflow.update"}
    assert {operation for key, operation in named.items() if key[0] is INTEGRATION} == {"integration.update"}
    assert {operation for key, operation in named.items() if key[0] is S} == {"skill.update"}
    assert {operation for key, operation in named.items() if key[0] is H} == {"hosted-application.update"}
    assert named[(C, "history")] == "conversation.edit-history"
