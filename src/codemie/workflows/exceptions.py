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

"""Workflow-scoped exceptions."""

MAX_FINDINGS_PER_EXECUTION = 100


class FeatureDisabledError(Exception):
    def __init__(self, message: str = "Feature is disabled"):
        self.message = message
        super().__init__(message)


class WorkflowNestingDepthExceededError(Exception):
    def __init__(self, current_depth: int, max_depth: int):
        self.current_depth = current_depth
        self.max_depth = max_depth
        super().__init__(f"Nesting depth {current_depth} exceeds maximum allowed depth {max_depth}")


class IteratorInputNotFoundError(Exception):
    def __init__(self, iter_key: str, state_id: str, detail: str = ""):
        self.iter_key = iter_key
        self.state_id = state_id
        super().__init__(
            f"Iterator input list '{iter_key}' was not found in the input of state '{state_id}'. "
            f"Check iter_key and the previous step output. {detail}"
        )


class SubWorkflowExecutionError(Exception):
    def __init__(self, execution_id: str, message: str = "Sub-workflow execution failed"):
        self.execution_id = execution_id
        self.message = message
        super().__init__(f"Sub-workflow {execution_id}: {message}")


class EmptyIteratorError(Exception):
    """Raised when an iterator (next.iter_key) resolves an empty list and the run cannot or must not continue."""

    def __init__(self, message: str = "Iterator resolved an empty list"):
        self.message = message
        super().__init__(message)


class SubWorkflowContractViolationError(SubWorkflowExecutionError):
    """A child workflow failed a runtime contract check. Never retried: a new child fails the same way."""

    RETRYABLE = False


MAX_FINDINGS_IN_ERROR = 3


class ContractViolationError(Exception):
    """Raised when a runtime input/output contract check fails. Never retried: the same packet fails again."""

    RETRYABLE = False

    def __init__(self, check: str, state_id: str, findings: list | None = None):
        self.check = check
        self.state_id = state_id
        self.findings = list(findings or [])
        super().__init__(
            f"Contract {check} check failed for state '{state_id}' ({len(self.findings)} finding(s))"
            f"{self._first_findings(self.findings)}"
        )

    @staticmethod
    def _first_findings(findings: list) -> str:
        """The first few `field: message` pairs, so the user sees what failed even if the finding row was dropped."""
        pairs = [
            f"{item.get('field') or '(output)'}: {item.get('message', '')}"
            for item in findings[:MAX_FINDINGS_IN_ERROR]
            if isinstance(item, dict)
        ]
        if not pairs:
            return ""
        more = f"; and {len(findings) - len(pairs)} more" if len(findings) > len(pairs) else ""
        return ": " + "; ".join(pairs) + more


CONTRACT_FAILURE_TYPES = (ContractViolationError, SubWorkflowContractViolationError)
