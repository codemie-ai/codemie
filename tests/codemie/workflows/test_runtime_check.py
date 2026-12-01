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

import pytest

from codemie.workflows.contracts.reader import (
    ContractField,
    ContractForm,
    OutputContract,
    classify_output_check_contract,
    classify_output_contract,
)
from codemie.workflows.contracts.runtime_check import RuntimeFinding, check_input, check_output


def _schema(*fields: ContractField) -> OutputContract:
    return OutputContract(ContractForm.SCHEMA, fields=fields, known_source=True)


class TestCheckInput:
    def test_missing_required_field(self):
        findings = check_input((ContractField("a", ("string",), True),), {})

        assert len(findings) == 1
        assert (findings[0].check, findings[0].field) == ("input", "a")

    def test_mistyped_field(self):
        findings = check_input((ContractField("a", ("string",), True),), {"a": 5})

        assert len(findings) == 1
        assert findings[0].field == "a"
        assert findings[0].expected == "string"
        assert findings[0].actual == "integer"

    def test_integer_accepted_for_number(self):
        assert check_input((ContractField("a", ("number",), True),), {"a": 5}) == []

    def test_bool_is_not_integer(self):
        assert len(check_input((ContractField("a", ("integer",), True),), {"a": True})) == 1

    def test_null_only_satisfies_null_types(self):
        assert len(check_input((ContractField("a", ("string",), True),), {"a": None})) == 1
        assert check_input((ContractField("a", ("string", "null"), True),), {"a": None}) == []

    def test_unknown_types_and_required_skipped(self):
        fields = (ContractField("a", None, None), ContractField("b", None, True))

        assert check_input(fields, {"a": 1, "b": [1]}) == []

    def test_optional_missing_field_ignored(self):
        assert check_input((ContractField("a", ("string",), False),), {}) == []

    def test_extra_key_ignored(self):
        assert check_input((ContractField("a", ("string",), True),), {"a": "x", "z": 1}) == []


class TestCheckOutput:
    def test_missing_required(self):
        findings = check_output(_schema(ContractField("a", ("string",), True)), {})

        assert [(f.check, f.field) for f in findings] == [("output", "a")]

    def test_mistyped(self):
        findings = check_output(_schema(ContractField("a", ("string",), True)), {"a": []})

        assert len(findings) == 1
        assert findings[0].actual == "array"

    def test_extra_key_ignored(self):
        assert check_output(_schema(ContractField("a", ("string",), True)), {"a": "x", "extra": 1}) == []

    @pytest.mark.parametrize("parsed", [[1], "text", 3, None])
    def test_non_object_gives_exactly_one_finding(self, parsed):
        findings = check_output(_schema(ContractField("a", ("string",), True)), parsed)

        assert len(findings) == 1
        assert findings[0].field == ""
        assert findings[0].expected == "object"

    @pytest.mark.parametrize("form", [ContractForm.EXAMPLE, ContractForm.LIST, ContractForm.INVALID, ContractForm.NONE])
    def test_other_forms_give_none(self, form):
        contract = OutputContract(form, fields=(ContractField("a", ("string",), True),))

        assert check_output(contract, {}) == []
        assert check_output(contract, "not an object") == []


def test_finding_is_frozen():
    finding = RuntimeFinding("input", "a", "string", "integer", "m")

    with pytest.raises(AttributeError):
        finding.field = "b"  # type: ignore[misc]


class TestWholeNumberFloat:
    @pytest.mark.parametrize("value", [3.0, 1e3])
    def test_whole_float_satisfies_integer(self, value):
        assert check_input((ContractField("count", ("integer",), True),), {"count": value}) == []
        assert check_output(_schema(ContractField("count", ("integer",), True)), {"count": value}) == []

    @pytest.mark.parametrize("value", [3.5, True])
    def test_fraction_and_bool_do_not_satisfy_integer(self, value):
        assert len(check_input((ContractField("count", ("integer",), True),), {"count": value})) == 1

    def test_message_is_bounded_and_uses_a_safe_name(self):
        findings = check_input((ContractField("a\x1b[31m" + "x" * 900, ("string",), True),), {})

        assert len(findings[0].message) <= 500
        assert "\x1b" not in findings[0].message


class TestOutputCheckContract:
    """The runtime output check reads a schema-form contract more widely than design-time derivation does."""

    def test_required_name_without_property_is_checked(self):
        contract = classify_output_check_contract('{"type":"object","properties":{},"required":["result"]}')

        findings = check_output(contract, {})

        assert [(f.field, f.expected, f.actual) for f in findings] == [("result", "any", "missing")]
        assert check_output(contract, {"result": 1}) == []

    def test_null_only_property_is_type_checked(self):
        contract = classify_output_check_contract('{"type":"object","properties":{"n":{"type":"null"}}}')

        assert [(f.field, f.actual) for f in check_output(contract, {"n": "text"})] == [("n", "string")]
        assert check_output(contract, {"n": None}) == []

    def test_parsed_schema_and_declared_fields_keep_their_order(self):
        schema = {"type": "object", "properties": {"a": {"type": ["null"]}, "b": {}}, "required": ["z", "a"]}

        contract = classify_output_check_contract(schema)

        assert contract.fields == (
            ContractField("a", ("null",), True),
            ContractField("b", None, False),
            ContractField("z", None, True),
        )

    def test_design_time_reading_is_unchanged(self):
        assert classify_output_contract('{"type":"object","properties":{},"required":["result"]}').fields == ()

    @pytest.mark.parametrize("value", ['[{"a": 1}]', '{"a": 1}', None, "not json {"])
    def test_non_schema_forms_pass_through(self, value):
        assert classify_output_check_contract(value) == classify_output_contract(value)
