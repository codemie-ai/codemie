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

from collections.abc import Mapping
from typing import Any

__all__ = ["DuplicateParameterError", "merge_parameters"]


class DuplicateParameterError(ValueError):
    def __init__(self, names: list[str]) -> None:
        super().__init__(f"the parameter sets of a list share the names {', '.join(names)}")
        self.names = tuple(names)


def merge_parameters(*sets: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    repeated: list[str] = []
    for parameters in sets:
        repeated.extend(name for name in parameters if name in merged and name not in repeated)
        merged.update(parameters)
    if repeated:
        raise DuplicateParameterError(repeated)
    return merged
