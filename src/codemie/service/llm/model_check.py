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

"""What the final model check needs to know about how a model was resolved."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelCheck:
    """The project a model was resolved for (None: the cohort decides) and the router it may be a tier of."""

    project: str | None = None
    router: str | None = None

    @classmethod
    def for_asset(cls, project: str | None, is_global: bool | None) -> ModelCheck:
        """The check for an assistant's or a workflow's models; for a global asset the cohort decides."""
        return cls(project=None if is_global else project or None)


def model_check_kwargs(check: ModelCheck | None) -> dict[str, ModelCheck]:
    """The model_check keyword for a model builder; nothing when there is no check to pass."""
    return {} if check is None else {"model_check": check}
