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

"""Clean-up of the stop payload that a resumed run keeps as its output."""

import json

from codemie.core.exceptions import USER_TOKEN_REQUIRED_CAUSE, parse_stop_cause
from codemie.core.workflow_models import WorkflowExecution, WorkflowExecutionState, WorkflowExecutionStatusEnum

EXECUTION_ID_KEYWORD = "execution_id.keyword"


def _is_stop_payload(output: str, execution_id: str) -> bool:
    """Tell whether the output is the payload of a sign-in stop.

    A token stop carries a `cause` (parse_stop_cause). An MCP stop has none, so it is matched by the JSON object
    that its AUTHENTICATION_REQUIRED state row holds.
    """
    if parse_stop_cause(output) == USER_TOKEN_REQUIRED_CAUSE:
        return True
    try:
        payload = json.loads(output)
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    states = WorkflowExecutionState.get_all_by_fields(fields={EXECUTION_ID_KEYWORD: execution_id})
    for state in states:
        if state.status != WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED or not state.output:
            continue
        try:
            if json.loads(state.output) == payload:
                return True
        except ValueError:
            continue
    return False


def clear_output_of_resolved_stop(workflow_execution: WorkflowExecution, execution_id: str) -> None:
    """A run that left its stop (SUCCEEDED, FAILED or ABORTED) must not keep the stop payload as its output.

    Call it only when the run does not stop again. A normal run leaves the output empty and the readers show the
    last step output. Any other output (an edited output, an error text) stays. The state row stays as history.
    """
    output = workflow_execution.output
    if isinstance(output, str) and output and _is_stop_payload(output, execution_id):
        workflow_execution.output = None
