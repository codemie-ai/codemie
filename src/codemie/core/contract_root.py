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

"""ContractRoot: reads a versioned JSON contract directory and builds validators over the schemas of one version.

The directory holds `index.json` (`current`, `versions.<n>.files`) and `schemas/v<n>/<file>`. Schemas are JSON Schema
2020-12 and `$ref` each other by file name. It lives in `codemie.core` so both the gateway and any other contract owner
can use it without the gateway importing `codemie.clients`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012


class ContractError(ValueError):
    """The contract is unusable: unknown version, missing index or schema file, or an index without a key it needs."""


class ContractRoot:
    def __init__(self, root: Path):
        self.root = root
        self._index: dict[str, Any] | None = None
        self._schemas: dict[int, dict[str, dict[str, Any]]] = {}
        self._registries: dict[int, Registry] = {}

    @staticmethod
    def read(path: Path) -> dict[str, Any]:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError) as e:
            raise ContractError(f"contract file unreadable: {path}: {e}") from e

    def index(self) -> dict[str, Any]:
        """The parsed index.json, read once like the schemas it lists."""
        if self._index is None:
            self._index = self.read(self.root / "index.json")
        return self._index

    def current(self) -> int:
        """The version this build speaks: the index's `current`."""
        value = self.index().get("current")
        if not isinstance(value, int) or isinstance(value, bool):
            raise ContractError("contract index has no current version")
        return value

    def window(self) -> list[int]:
        """The versions accepted: `current` and `current - 1`, those of them the index lists, sorted."""
        cur = self.current()
        listed = {int(v) for v in self.index().get("versions", {})}
        return sorted(v for v in (cur - 1, cur) if v in listed)

    def path(self, name: str) -> Path:
        """Path of a file inside the contract directory, e.g. `catalogue.json` or `vectors/url.json`."""
        return self.root / name

    def files(self, version: int) -> list[str]:
        entry = self.index().get("versions", {}).get(str(version))
        if not isinstance(entry, dict) or not entry.get("files"):
            raise ContractError(f"contract version {version} is not listed in the index")
        return list(entry["files"])

    def schemas(self, version: int) -> dict[str, dict[str, Any]]:
        if version not in self._schemas:
            self._schemas[version] = {
                name: self.read(self.root / "schemas" / f"v{version}" / name) for name in self.files(version)
            }
        return self._schemas[version]

    def registry(self, version: int) -> Registry:
        if version not in self._registries:
            resources = [
                (name, Resource.from_contents(schema, default_specification=DRAFT202012))
                for name, schema in self.schemas(version).items()
            ]
            self._registries[version] = Registry().with_resources(resources)
        return self._registries[version]

    def load_schema(self, name: str, version: int | None = None) -> dict[str, Any]:
        """The parsed schema file `name` of a version (default: current)."""
        version = version or self.current()
        schemas = self.schemas(version)
        if name not in schemas:
            raise ContractError(f"no schema {name!r} in contract version {version}")
        return schemas[name]

    def validator(self, ref: str, version: int | None = None) -> Draft202012Validator:
        """Validator for a schema file, or for a sub-schema: "e5.schema.json#/$defs/request"."""
        version = version or self.current()
        name = ref.partition("#")[0]
        schema = self.load_schema(name, version) if "#" not in ref else {"$ref": ref}
        return Draft202012Validator(schema, registry=self.registry(version))
