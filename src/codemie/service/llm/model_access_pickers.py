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

"""Chat and router pickers narrowed to what ModelAccess lets a cohort-limited user run.

Without a cohort limit every list is returned as is. A picker shows a model or a router only when execution
would run it, so both apply the same ModelAccess rules.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from codemie.service.llm.model_access import ModelAccess
from codemie.service.llm.model_access_context import cohort_defaults, cohort_list

if TYPE_CHECKING:
    from codemie.configs.llm_config import LLMModel, LlmRouterOption
    from codemie.core.models import Application
    from codemie.rest_api.security.user import User


def narrow_models_by_cohort(models: list[LLMModel], user: User | None, project: Application | None) -> list[LLMModel]:
    """Limit a picker to what ModelAccess allows (platform, cohort, project or override) for a cohort-limited
    user; without a cohort limit the list is returned as is."""
    if user is None or cohort_list("picker_models") is None:
        return models
    return ModelAccess.for_user(user.id, project).filter(models)


def cohort_default_models(user: User | None) -> tuple[str, ...]:
    """The defaults of a cohort-limited user's cohorts, in cohort order; empty without a cohort limit."""
    if user is None:
        return ()
    return cohort_defaults("picker_default")


def narrow_router_options_by_cohort(options: list[LlmRouterOption], user: User | None) -> list[LlmRouterOption]:
    """Keep a router only when execution would run it: every model it can call passes the platform and cohort
    steps. The options are already narrowed by the project or override, so no project is checked here."""
    if user is None or cohort_list("picker_routers") is None:
        return options
    access = ModelAccess.for_user(user.id, None)
    return [option for option in options if access.allows(option.base_name)]
