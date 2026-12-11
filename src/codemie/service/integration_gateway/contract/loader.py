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

"""Gateway contract loader: reads contract/index.json and builds validators over the schemas of one version.

Schemas are JSON Schema 2020-12 and `$ref` each other by file name. `contract_path(name)` resolves any file shipped
inside the contract package directory (catalogue, vectors).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from codemie.core.contract_root import ContractError, ContractRoot

__all__ = ["ROOT", "ContractError", "contract_path", "current", "load_schema", "validator", "window"]

ROOT = Path(__file__).resolve().parent
_ROOT = ContractRoot(ROOT)


def _index() -> dict[str, Any]:
    """The parsed index.json, read once like the schemas it lists."""
    return _ROOT.index()


def current() -> int:
    """The version this build speaks: the index's `current`."""
    return _ROOT.current()


def window() -> list[int]:
    """The versions accepted: `current` and `current - 1`, those of them the index lists, sorted."""
    return _ROOT.window()


def contract_path(name: str) -> Path:
    """Path of a file inside the contract package directory, e.g. `catalogue.json` or `vectors/url.json`."""
    return _ROOT.path(name)


def load_schema(name: str, version: int | None = None) -> dict[str, Any]:
    """The parsed schema file `name` of a version (default: current)."""
    return _ROOT.load_schema(name, version)


def validator(ref: str, version: int | None = None) -> Draft202012Validator:
    """Validator for a schema file, or for a sub-schema: "e5.schema.json#/$defs/request"."""
    return _ROOT.validator(ref, version)
