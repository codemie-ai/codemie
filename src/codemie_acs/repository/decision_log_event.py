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

import re
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, Final, Literal

REFUSED_CHARACTERS: Final = re.compile(r"[\x00\ud800-\udfff]")
REPLACEMENT_CHARACTER: Final = "\ufffd"


@dataclass(frozen=True)
class DecisionLogEvent:
    event_id: str
    event_type: str
    occurred_at: datetime
    table: Literal["decision", "delegated_use"]
    caller_id: str | None = None
    subject_id: str | None = None
    subject_type: str | None = None
    channel: str | None = None
    correlation_id: str | None = None
    object_type: str | None = None
    operation: str | None = None
    permission: str | None = None
    object_id: str | None = None
    project_key: str | None = None
    mode: str | None = None
    epoch: int | None = None
    rule_revision: str | None = None
    xact_id: str | None = None
    snapshot: str | None = None
    legacy_verdict: str | None = None
    native_verdict: str | None = None
    difference_class: str | None = None
    credential_source: str | None = None
    cause: str | None = None
    known_difference_id: str | None = None
    provenance: Any = None
    legacy_input_loaded_at: Any = None
    list_filters: Any = None
    compared_number: int | None = None
    container_id: str | None = None
    execution_type: str | None = None
    execution_id: str | None = None
    dependency_type: str | None = None
    dependency_id: str | None = None
    row_scope: str | None = None
    custody: str | None = None
    represented_identity_id: str | None = None
    actor_id: str | None = None
    principal_type: str | None = None
    credential_owner_id: str | None = None
    system_authority: str | None = None
    delegation_source: str | None = None
    propagated_attributes: Any = None

    def __post_init__(self) -> None:
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, str) and REFUSED_CHARACTERS.search(value):
                object.__setattr__(self, field.name, REFUSED_CHARACTERS.sub(REPLACEMENT_CHARACTER, value))
