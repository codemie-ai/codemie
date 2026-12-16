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


from codemie.core.workflow_models.workflow_execution import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    WorkflowExecutionStatusEnum as Status,
)


def test_status_sets():
    assert frozenset({Status.IN_PROGRESS, Status.RECOVERING}) == ACTIVE_STATUSES
    assert frozenset({Status.SUCCEEDED, Status.FAILED, Status.ABORTED, Status.INTERRUPTED}) == TERMINAL_STATUSES
    assert isinstance(ACTIVE_STATUSES, frozenset)
    assert isinstance(TERMINAL_STATUSES, frozenset)
    for status in (Status.NEEDS_TRIAGE, Status.NOT_STARTED, Status.AUTHENTICATION_REQUIRED):
        assert status not in ACTIVE_STATUSES
        assert status not in TERMINAL_STATUSES
