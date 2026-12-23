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

"""Request-free prepare/start callbacks for an automatic resume (no HTTP request, no user token).

`resume_locally(..., ResumeSource.AUTOMATIC, prepare, start, held_generation=g)` calls `prepare` after it wrote
IN_PROGRESS under the claimed generation, then `start`. Both callbacks raise plain exceptions on a refusal:
`resume_locally` turns them into an ERROR result.
"""

from __future__ import annotations

from collections.abc import Callable

from codemie.configs import logger
from codemie.core.ability import Ability, Action
from codemie.core.dependecies import set_disable_prompt_cache
from codemie.core.thread_context import ContextThread
from codemie.core.workflow_models.workflow_config import WorkflowMode
from codemie.service.request_summary_manager import request_summary_manager as request_summary_manager_module
from codemie.service.workflow_service import WorkflowService
from codemie.workflows.execution_registry import execution_registry
from codemie.workflows.ownership import Ownership
from codemie.workflows.workflow import WorkflowExecutor


def _load_owner_and_config(execution_id: str):
    """Find the execution, its config and its active owner; refuse what must not resume."""
    # Deferred: the trigger bindings package pulls in heavy modules.
    from codemie.triggers.bindings.utils import resolve_trigger_user

    execution = WorkflowService().find_workflow_execution_by_id(execution_id)
    if execution is None:
        raise ValueError(f"Workflow execution {execution_id} not found")
    if execution.created_by is None or not execution.created_by.user_id:
        raise ValueError(f"Workflow execution {execution_id} has no owner")

    workflow_config = WorkflowService().get_workflow(execution.workflow_id)
    user = resolve_trigger_user(execution.created_by.user_id)
    if user is None:
        raise ValueError(f"Owner of workflow execution {execution_id} is not active")

    if not Ability(user).can(Action.READ, workflow_config):
        raise PermissionError(f"Owner has no read access to workflow {execution.workflow_id}")

    if workflow_config.mode == WorkflowMode.AUTONOMOUS:
        raise ValueError("Autonomous workflows are disabled: only sequential workflows can be executed")
    return execution, workflow_config, user


def _create_resume_executor(execution, workflow_config, user, ownership: Ownership) -> WorkflowExecutor:
    # The pod died before the first checkpoint: there is nothing to resume from. Start from the saved input.
    has_checkpoints = bool(execution.checkpoints)
    return WorkflowExecutor.create_executor(
        workflow_config=workflow_config,
        user_input=None if has_checkpoints else execution.prompt,
        user=user,
        **({"resume_execution": True} if has_checkpoints else {}),
        file_names=execution.file_names,
        execution_id=execution.execution_id,
        disable_cache=True,
        automatic_resume=True,
        held_ownership=ownership,
    )


def build_callbacks(
    execution_id: str,
) -> tuple[Callable[[Ownership], WorkflowExecutor], Callable[[WorkflowExecutor], None]]:
    """Return (prepare, start) for one automatic resume of `execution_id`."""

    def prepare(ownership: Ownership) -> WorkflowExecutor:
        execution, workflow_config, user = _load_owner_and_config(execution_id)
        request_summary_manager_module.create_request_summary(
            request_id=execution.execution_id,
            project_name=workflow_config.project,
            user=user.as_user_model(),
        )
        set_disable_prompt_cache(True)
        return _create_resume_executor(execution, workflow_config, user, ownership)

    def start(executor: WorkflowExecutor) -> None:
        def run() -> None:
            try:
                executor.stream()
            except Exception as exc:
                # Class name only: messages can echo connection strings or user data.
                logger.error(f"Automatic resume of execution {execution_id} failed ({type(exc).__name__})")
            finally:
                execution_registry.release_slot(execution_id)

        # The run sees the context that prepare set (prompt-cache flag, request summary), as a background task of
        # the manual endpoint does.
        ContextThread(
            target=run,
            keep_time=False,
            name=f"auto-resume-{execution_id}",
            daemon=True,
        ).start()

    return prepare, start
