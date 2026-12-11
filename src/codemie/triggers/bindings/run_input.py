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

"""What a scheduler run is recorded with: the prompt rules and the input shape, shared by cron and "Run now"."""

from __future__ import annotations

from typing import Any

from codemie.configs import config, logger

DEFAULT_TASK_PROMPT = "Do it"


def normalize_prompt(prompt: Any, setting_id: str | None = None) -> str:
    """Strip, truncate to SCHEDULER_PROMPT_SIZE_LIMIT and default the prompt, so history shows what runs."""
    if not prompt:
        return DEFAULT_TASK_PROMPT

    prompt = str(prompt).strip()
    if len(prompt) > config.SCHEDULER_PROMPT_SIZE_LIMIT:
        logger.warning("Prompt too long in setting %s, truncating", setting_id)
        prompt = prompt[: config.SCHEDULER_PROMPT_SIZE_LIMIT]

    return prompt or DEFAULT_TASK_PROMPT


def build_run_input(
    *,
    task: str | None = None,
    assistant_id: str | None = None,
    workflow_id: str | None = None,
    resource_id: str | None = None,
) -> dict[str, str] | None:
    """The input_data of a SchedulerRun row; None when there is nothing to record."""
    input_data: dict[str, str] = {}
    if task:
        input_data["task"] = task
    if assistant_id:
        input_data["assistantId"] = assistant_id
    elif workflow_id:
        input_data["workflowId"] = workflow_id
    if resource_id:
        input_data["resourceId"] = resource_id
    return input_data or None
