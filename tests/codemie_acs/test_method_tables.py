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

import pytest

from codemie_acs.service.registry.method_tables import METHOD_TABLES
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.vocabulary import ObjectType, OperationVerb

A, DS, W, INTEGRATION, S = (
    ObjectType.ASSISTANT,
    ObjectType.DATA_SOURCE,
    ObjectType.WORKFLOW,
    ObjectType.INTEGRATION,
    ObjectType.SKILL,
)
OPERATIONS = {(entry.name, entry.type): entry for entry in SHIPPED_REGISTRY.operations}
KEYS = {(entry.table, entry.key): entry.operations for entry in METHOD_TABLES}
SEND = ("assistant.a2a-send", "assistant:use", A, OperationVerb.USE)
MANAGE_RUNS = ("assistant.manage-runs", "assistant:use", A, OperationVerb.MANAGE)
HOST_USE = (
    ("assistant.use", "assistant:use", A, OperationVerb.USE),
    ("platform-tool.read-all", "platform-tool:read-all", None, None),
    ("analytics.read-project", "analytics:read-project", None, None),
)
EXPECTED_OPERATIONS = {
    ("a2a", "SendMessage"): (SEND,),
    ("a2a", "SendStreamingMessage"): (SEND,),
    ("a2a", "GetTask"): (("a2a-task.read", "assistant:use", A, OperationVerb.USE), MANAGE_RUNS),
    ("a2a", "CancelTask"): (("a2a-task.cancel", "assistant:use", A, OperationVerb.USE), MANAGE_RUNS),
    ("a2a", "GetExtendedAgentCard"): (("assistant.a2a-card", "assistant:use", A, OperationVerb.USE),),
    ("a2a", "SendMessage with taskId"): (SEND, MANAGE_RUNS),
    ("a2a", "SendStreamingMessage with taskId"): (SEND, MANAGE_RUNS),
    ("tool-execution", "file-analysis"): (("tool.invoke-file", "tool:invoke", None, None),),
    ("tool-execution", "inline-tool-creds"): (("tool.invoke-direct", "tool:invoke", None, None),),
    ("tool-execution", "system-integration"): (
        ("tool.invoke-integration", "tool:invoke", None, None),
        ("integration.use", "integration:use", INTEGRATION, OperationVerb.USE),
        ("personal-integration.use", "personal-integration:use", None, None),
        ("data-source.use", "data-source:use", DS, OperationVerb.USE),
    ),
    ("script-tool-call", "*"): (("workspace.script-tool", "workspace:execute-script", None, None),),
    ("platform-toolkit", "get_assistants"): (*HOST_USE, ("assistant.list", "assistant:read", A, OperationVerb.ANY)),
    ("platform-toolkit", "get_conversation_metrics"): HOST_USE,
    ("platform-toolkit", "get_spending"): HOST_USE,
    ("platform-toolkit", "get_conversation_analytics"): HOST_USE,
    ("platform-toolkit", "get_raw_conversations"): (
        ("conversation.admin-read-raw", "conversation:admin-read-raw", None, None),
    ),
    ("platform-toolkit", "get_key_spending"): (("platform-tool.read-all", "platform-tool:read-all", None, None),),
    ("export", "assistant"): (("export.assistant", "assistant:read", A, OperationVerb.EDIT),),
    ("export", "workflow"): (("export.workflow", "workflow:read", W, OperationVerb.EDIT),),
    ("export", "datasource"): (("export.datasource", "data-source:read", DS, OperationVerb.VIEW),),
    ("export", "skill"): (("export.skill", "skill:read", S, OperationVerb.VIEW),),
    ("export", "category"): (("export.category", "category:read", None, None),),
    ("export", "integration:project"): (("export.integration", "integration:read", INTEGRATION, OperationVerb.MANAGE),),
    ("export", "integration:user"): (("export.personal-integration", "personal-integration:read", None, None),),
    ("export", "integration:named-only"): (("integration.read", "integration:read", INTEGRATION, OperationVerb.VIEW),),
}


def _keys(table: str) -> set[str]:
    return {key for name, key in KEYS if name == table}


def test_any_proxy_path_has_the_proxy_operation():
    assert _keys("llm-proxy") == {"*"}
    assert KEYS[("llm-proxy", "*")] == (("llm-proxy.invoke", None),)


@pytest.mark.parametrize("key", sorted(EXPECTED_OPERATIONS), ids=" ".join)
def test_each_key_names_its_catalog_operations(key):
    entries = [OPERATIONS[ref] for ref in KEYS[key]]

    assert (
        tuple((entry.name, entry.permission_code, entry.type, entry.verb) for entry in entries)
        == (EXPECTED_OPERATIONS[key])
    )


def test_each_key_except_the_proxy_paths_is_checked():
    assert set(KEYS) - {key for key in KEYS if key[0] == "llm-proxy"} == set(EXPECTED_OPERATIONS)


def test_the_shipped_registry_holds_the_method_tables():
    assert SHIPPED_REGISTRY.method_tables == METHOD_TABLES
