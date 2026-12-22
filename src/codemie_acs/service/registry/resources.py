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

from codemie_acs.vocabulary import ObjectType

RESOURCES: Final[tuple[str, ...]] = (
    *(object_type.value for object_type in ObjectType),
    "conversation-analysis",
    "personal-integration",
    "conversation-folder",
    "user-preference",
    "account",
    "workspace",
    "mapping",
    "guardrail",
    "trigger-setting",
    "file",
    "background-task",
    "project",
    "user",
    "budget",
    "project-budget",
    "budget-group",
    "cost-center",
    "provisioning",
    "customer-config",
    "dynamic-config",
    "activity-event",
    "log",
    "llm-model",
    "llm-proxy",
    "speech",
    "platform",
    "metric",
    "marketplace",
    "category",
    "template",
    "generator",
    "tool",
    "virtual-assistant",
    "provider",
    "vendor",
    "mcp-catalog",
    "oauth-connection",
    "analytics",
    "platform-tool",
    "cli-analytics",
    "leaderboard",
    "usage-attribution",
    "skill-event",
    "ai-kata",
    "feedback",
    "role",
    "assignment",
    "override",
    "effective-permission",
    "access-history",
    "audit",
    "decision",
    "directory",
    "ownership",
    "acs-mode",
    "acs-record",
    "a2a",
    "public",
)
