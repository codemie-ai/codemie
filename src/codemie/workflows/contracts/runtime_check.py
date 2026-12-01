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

"""Pure runtime contract checks (EPMCDME-16507): compare a live value with a declared top-level contract.

Only missing required fields and top-level type mismatches are reported. Extra keys are never reported, fields whose
`types` / `required` the contract does not state are skipped, and only `ContractForm.SCHEMA` output contracts are
checked. Null satisfies only a type list that contains "null"; an integer satisfies "number" and a whole-number
float satisfies "integer".
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from codemie.workflows.contracts.policy import MAX_MESSAGE_LENGTH, safe_name
from codemie.workflows.contracts.reader import ContractField, ContractForm, OutputContract

CHECK_INPUT = "input"
CHECK_OUTPUT = "output"


@dataclass(frozen=True)
class RuntimeFinding:
    check: str
    field: str
    expected: str
    actual: str
    message: str


def check_input(fields: Sequence[ContractField], context: Mapping[str, object]) -> list[RuntimeFinding]:
    return _check_fields(CHECK_INPUT, fields, context)


def check_output(contract: OutputContract, parsed: object) -> list[RuntimeFinding]:
    if contract.form is not ContractForm.SCHEMA:
        return []
    if not isinstance(parsed, dict):
        actual = _type_name(parsed)
        return [RuntimeFinding(CHECK_OUTPUT, "", "object", actual, f"Output is not an object (got {actual})")]
    return _check_fields(CHECK_OUTPUT, contract.fields, parsed)


def _check_fields(check: str, fields: Sequence[ContractField], values: Mapping[str, object]) -> list[RuntimeFinding]:
    findings: list[RuntimeFinding] = []
    for field in fields:
        if field.name not in values:
            if field.required is True:
                expected = "|".join(field.types) if field.types else "any"
                findings.append(
                    RuntimeFinding(
                        check,
                        field.name,
                        expected,
                        "missing",
                        _message(f"Required field '{safe_name(field.name)}' is missing"),
                    )
                )
            continue
        if not field.types:
            continue
        value = values[field.name]
        if not _satisfies(value, field.types):
            expected = "|".join(field.types)
            actual = _type_name(value)
            findings.append(
                RuntimeFinding(
                    check,
                    field.name,
                    expected,
                    actual,
                    _message(f"Field '{safe_name(field.name)}' expected {expected}, got {actual}"),
                )
            )
    return findings


def _message(text: str) -> str:
    return text[:MAX_MESSAGE_LENGTH]


# bool before int: a bool is an int in Python but "boolean" in JSON
_JSON_TYPE_NAMES = (
    (bool, "boolean"),
    (int, "integer"),
    (float, "number"),
    (str, "string"),
    (list, "array"),
    (dict, "object"),
)


def _type_name(value: object) -> str:
    if value is None:
        return "null"
    return next((name for kind, name in _JSON_TYPE_NAMES if isinstance(value, kind)), type(value).__name__)


def _satisfies(value: object, types: tuple[str, ...]) -> bool:
    actual = _type_name(value)
    if actual in types:
        return True
    if actual == "integer":
        return "number" in types
    # JSON Schema treats a whole-number float (3.0, 1e3) as a valid integer
    return actual == "number" and "integer" in types and isinstance(value, float) and value.is_integer()
