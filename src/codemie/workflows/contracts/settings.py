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

"""Workflow-level contract settings (EPMCDME-16503, parent §6.1, §6.2).

`save_validation`, `runtime_validation` and `require_input_contracts` are not declared fields of the workflow config;
they are read from the `yaml_config` text here, in one place. `save_validation` drives the save-time linker and
`runtime_validation` the runtime checker; neither takes its value from the other. A missing or non-conforming value
gives the default: rejecting bad values is the schema stage's job, never this reader's.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import yaml

from codemie.workflows.constants import ContractValidationMode

if TYPE_CHECKING:
    from codemie.core.workflow_models.workflow_config import WorkflowConfigBase

DEFAULT_MODE = ContractValidationMode.WARN
SAVE_VALIDATION_KEY = "save_validation"
RUNTIME_VALIDATION_KEY = "runtime_validation"


@dataclass(frozen=True)
class ContractSettings:
    mode: ContractValidationMode = DEFAULT_MODE
    require_input_contracts: bool = False
    runtime_mode: ContractValidationMode = DEFAULT_MODE


def read_contract_settings(config: WorkflowConfigBase, document: object = None) -> ContractSettings:
    """Read the workflow-level `save_validation`, `runtime_validation` and `require_input_contracts` keys.

    `document` is that text already parsed by the caller; without it the text is parsed here.
    """
    document = document if isinstance(document, dict) else _load_document(getattr(config, "yaml_config", None))
    return ContractSettings(
        mode=read_mode(document.get(SAVE_VALIDATION_KEY)),
        require_input_contracts=document.get("require_input_contracts") is True,
        runtime_mode=read_mode(document.get(RUNTIME_VALIDATION_KEY)),
    )


def _load_document(text: object) -> dict[str, object]:
    if not isinstance(text, str) or not text.strip():
        return {}
    try:
        document = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def read_mode(value: object, default: ContractValidationMode = DEFAULT_MODE) -> ContractValidationMode:
    """A `save_validation` or `runtime_validation` value as a mode; anything else gives `default`."""
    if isinstance(value, str):
        try:
            return ContractValidationMode(value)
        except ValueError:
            pass
    return default
