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

from enum import Enum


class _NotGiven(Enum):
    NOT_GIVEN = "not_given"


# Marks an argument the caller did not pass, so an explicit None (e.g. an uncapped tool selection limit) stays
# distinct. An enum member (not a bare object()) so type checkers can narrow it out of the union.
NOT_GIVEN = _NotGiven.NOT_GIVEN

# tool_selection_limit: a count, None for uncapped (smart mode), or NOT_GIVEN to use the default.
ToolSelectionLimit = int | None | _NotGiven


def resolve_tool_selection_limit(limit: ToolSelectionLimit, default: int) -> int | None:
    """Normalise a tool selection limit: NOT_GIVEN or non-positive gives default, None stays uncapped."""
    if limit is NOT_GIVEN or (limit is not None and limit <= 0):
        return default
    return limit
