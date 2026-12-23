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

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codemie.configs.llm_config import LLMModel


def model_aliases(model: str) -> set[str]:
    """The names a model can be referred to by: the given name plus the base_name and deployment_name
    of the one catalog model it names. An unknown name (a router, a test value) is only itself.

    The name picks a single catalog entry, by base_name first and by deployment_name otherwise, so a
    name that also appears on another entry never pulls in that entry's names.
    """
    entry = catalog_entry(model)
    if entry is None:
        return {model}
    return {model} | {name for name in (entry.base_name, entry.deployment_name) if name}


def model_in_override(allowed_models: Iterable[str], *names: str | None) -> bool:
    """Whether a model, named by any of the given names, is in a user override's model list.

    The one rule behind every "does the override allow this model" question (resolution, asset creation,
    the OCR model and the model and router lists). Callers pass the names the model can be referred to by:
    model_aliases() for a name taken from a request, base_name and deployment_name for a catalog entry,
    base_name alone for a router.
    """
    allowed = set(allowed_models)
    return any(name in allowed for name in names if name)


def catalog_base_name(model: str | None) -> str | None:
    """The base_name of the catalog model a name refers to; an unknown name (a router) is returned as is.

    Project settings store deployment names, while execution looks models up by base_name (the
    ReAct check, file tools, history replay), so a model taken from project settings is converted.
    """
    if not model:
        return model
    entry = catalog_entry(model)
    return entry.base_name if entry is not None and entry.base_name else model


def catalog_entry(model: str, catalog: list[LLMModel] | None = None) -> LLMModel | None:
    """The one catalog model a name refers to: by base_name first, then by deployment_name.

    A caller that already holds the catalog passes it, so it is not read again.
    """
    if catalog is None:
        from codemie.service.llm_service.llm_service import llm_service

        catalog = llm_service.get_all_llm_model_info()
    return next((m for m in catalog if m.base_name == model), None) or next(
        (m for m in catalog if m.deployment_name == model), None
    )
