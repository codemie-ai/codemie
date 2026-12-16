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

from fastapi import status

from codemie.configs import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.workflow_models import WorkflowExecution


def validate_execution_workflow(
    execution: WorkflowExecution | None, execution_id: str, workflow_id: str | None
) -> WorkflowExecution:
    """Apply the existing workflow-execution association error contract."""
    if not execution:
        raise ExtendedHTTPException(
            code=status.HTTP_404_NOT_FOUND,
            message="Execution Not Found",
            details="The specified execution was not found.",
            help="",
        )
    if workflow_id and execution.workflow_id != workflow_id:
        logger.warning(
            f"Workflow-execution mismatch: execution {execution_id} "
            f"belongs to workflow {execution.workflow_id}, not {workflow_id}"
        )
        raise ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message="Invalid Request",
            details=f"Execution {execution_id} does not belong to workflow {workflow_id}.",
            help="Please verify the workflow_id and execution_id match.",
        )
    return execution
