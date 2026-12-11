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

"""What a trigger actor hands back to its caller (the scheduler's tracked-run wrappers).

TypedDicts keep the plain-dict wire shape. Webhook callers ignore the result.
"""

from __future__ import annotations

from typing import Any, Literal, TypedDict


class ActorOutcome(TypedDict):
    """The actor did not run the job: it failed to start (`failed`) or deliberately passed (`skipped`)."""

    status: Literal["failed", "skipped"]
    reason: str


class InvocationResult(TypedDict, total=False):
    """What an assistant or workflow invocation hands back after it was accepted."""

    conversation_id: str
    resource_execution_id: str
    metrics: dict[str, Any]
