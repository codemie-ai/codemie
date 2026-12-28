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

"""The ModelAccess the chat and router pickers narrow to for a cohort-limited user, so that a picker offers and
marks only what a run keeps."""

from __future__ import annotations

from typing import TYPE_CHECKING

from codemie.service.llm.model_availability_service import cohort_model_access

if TYPE_CHECKING:
    from codemie.core.models import Application
    from codemie.rest_api.security.user import User
    from codemie.service.llm.model_access import ModelAccess


def picker_access(user: User | None, project: Application | None, context: str) -> ModelAccess | None:
    """The user's access in the project, or None when no cohort limit applies and the picker lists as usual."""
    if user is None:
        return None
    return cohort_model_access(user.id, project, context=context)
