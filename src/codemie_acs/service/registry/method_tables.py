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

from collections.abc import Mapping
from typing import Final

from codemie_acs.service.registry.entries import MethodTableEntry, OperationKey
from codemie_acs.service.registry.operations import operation_key

_SEND: Final = operation_key("assistant.a2a-send")
_MANAGE_RUNS: Final = operation_key("assistant.manage-runs")
_HOST_USE: Final = (
    operation_key("assistant.use"),
    operation_key("platform-tool.read-all"),
    operation_key("analytics.read-project"),
)


def _entries(table: str, rows: Mapping[str, tuple[OperationKey, ...]]) -> tuple[MethodTableEntry, ...]:
    return tuple(MethodTableEntry(table, key, operations) for key, operations in rows.items())


METHOD_TABLES: Final[tuple[MethodTableEntry, ...]] = (
    *_entries(
        "a2a",
        {
            "SendMessage": (_SEND,),
            "SendStreamingMessage": (_SEND,),
            "GetTask": (operation_key("a2a-task.read"), _MANAGE_RUNS),
            "CancelTask": (operation_key("a2a-task.cancel"), _MANAGE_RUNS),
            "GetExtendedAgentCard": (operation_key("assistant.a2a-card"),),
            "SendMessage with taskId": (_SEND, _MANAGE_RUNS),
            "SendStreamingMessage with taskId": (_SEND, _MANAGE_RUNS),
        },
    ),
    *_entries(
        "tool-execution",
        {
            "file-analysis": (operation_key("tool.invoke-file"),),
            "inline-tool-creds": (operation_key("tool.invoke-direct"),),
            "system-integration": (
                operation_key("tool.invoke-integration"),
                operation_key("integration.use"),
                operation_key("personal-integration.use"),
                operation_key("data-source.use"),
            ),
        },
    ),
    *_entries("script-tool-call", {"*": (operation_key("workspace.script-tool"),)}),
    *_entries(
        "platform-toolkit",
        {
            "get_assistants": (*_HOST_USE, operation_key("assistant.list")),
            "get_conversation_metrics": _HOST_USE,
            "get_spending": _HOST_USE,
            "get_conversation_analytics": _HOST_USE,
            "get_raw_conversations": (operation_key("conversation.admin-read-raw"),),
            "get_key_spending": (operation_key("platform-tool.read-all"),),
        },
    ),
    *_entries("llm-proxy", {"*": (operation_key("llm-proxy.invoke"),)}),
    *_entries(
        "export",
        {
            "assistant": (operation_key("export.assistant"),),
            "workflow": (operation_key("export.workflow"),),
            "datasource": (operation_key("export.datasource"),),
            "skill": (operation_key("export.skill"),),
            "category": (operation_key("export.category"),),
            "integration:project": (operation_key("export.integration"),),
            "integration:user": (operation_key("export.personal-integration"),),
            "integration:named-only": (operation_key("integration.read"),),
        },
    ),
)
