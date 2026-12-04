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

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

_toolkit_governance_warnings: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "toolkit_governance_warnings", default=None
)


def clear_toolkit_governance_warnings() -> None:
    _toolkit_governance_warnings.set([])


def record_toolkit_governance_warning(warning: dict[str, Any]) -> None:
    warnings = list(_toolkit_governance_warnings.get() or [])
    warnings.append(dict(warning))
    _toolkit_governance_warnings.set(warnings)


def get_toolkit_governance_warnings(*, clear: bool = True) -> list[dict[str, Any]]:
    warnings = list(_toolkit_governance_warnings.get() or [])
    if clear:
        clear_toolkit_governance_warnings()
    return warnings


__all__ = [
    "clear_toolkit_governance_warnings",
    "get_toolkit_governance_warnings",
    "record_toolkit_governance_warning",
]
