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

"""ContractRoot: the one reader of a versioned JSON contract directory (index, current, window, schemas, validator)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import ValidationError

from codemie.core.contract_root import ContractError, ContractRoot


def _root(tmp_path: Path, index: dict | None = None) -> ContractRoot:
    (tmp_path / "schemas" / "v2").mkdir(parents=True)
    (tmp_path / "schemas" / "v1").mkdir(parents=True)
    index = (
        index
        if index is not None
        else {
            "current": 2,
            "versions": {"1": {"files": ["a.schema.json"]}, "2": {"files": ["a.schema.json", "b.schema.json"]}},
        }
    )
    (tmp_path / "index.json").write_text(json.dumps(index))
    a = {
        "type": "object",
        "required": ["x"],
        "properties": {"x": {"type": "integer"}},
        "$defs": {"d": {"type": "string"}},
    }
    b = {"type": "object", "properties": {"a": {"$ref": "a.schema.json"}}}
    for v in ("v1", "v2"):
        (tmp_path / "schemas" / v / "a.schema.json").write_text(json.dumps(a))
    (tmp_path / "schemas" / "v2" / "b.schema.json").write_text(json.dumps(b))
    return ContractRoot(tmp_path)


def test_current_window_and_index_cached(tmp_path):
    root = _root(tmp_path)

    assert root.current() == 2
    assert root.window() == [1, 2]
    assert root.index() is root.index()


def test_window_keeps_only_listed_versions(tmp_path):
    root = _root(tmp_path, {"current": 3, "versions": {"3": {"files": ["a.schema.json"]}}})

    assert root.window() == [3]


@pytest.mark.parametrize("index", [{}, {"current": True}, {"current": "1"}])
def test_current_requires_an_int(tmp_path, index):
    with pytest.raises(ContractError):
        _root(tmp_path, index).current()


def test_missing_index_is_a_contract_error(tmp_path):
    with pytest.raises(ContractError):
        ContractRoot(tmp_path).index()


def test_path_and_load_schema(tmp_path):
    root = _root(tmp_path)

    assert root.path("index.json").is_file()
    assert root.load_schema("a.schema.json")["required"] == ["x"]
    with pytest.raises(ContractError):
        root.load_schema("b.schema.json", 1)
    with pytest.raises(ContractError):
        root.load_schema("a.schema.json", 9)


def test_validator_resolves_refs_and_sub_schemas(tmp_path):
    root = _root(tmp_path)

    root.validator("b.schema.json").validate({"a": {"x": 1}})
    with pytest.raises(ValidationError):
        root.validator("b.schema.json").validate({"a": {"x": "no"}})
    root.validator("a.schema.json#/$defs/d").validate("s")
    with pytest.raises(ValidationError):
        root.validator("a.schema.json#/$defs/d", 1).validate(1)
