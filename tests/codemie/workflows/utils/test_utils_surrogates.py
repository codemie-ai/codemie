# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

from codemie.workflows.utils.utils import convert_value, parse_from_string_representation

BOOK = chr(0x1F4DA)
REPL = chr(0xFFFD)
HI = r"\ud83d"
LO = r"\udcda"

LONE_EXPECTED = "x " + REPL + " y"


def _assert_encodable(value):
    if isinstance(value, str):
        value.encode("utf-8")
    elif isinstance(value, dict):
        for item in value.values():
            _assert_encodable(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _assert_encodable(item)


@pytest.mark.parametrize(
    "text, expected",
    [
        pytest.param('{"pr_description": "' + HI + LO + '"}', BOOK, id="ast-valid-pair"),
        pytest.param('{"pr_description": "x ' + HI + ' y"}', LONE_EXPECTED, id="ast-lone"),
        pytest.param('{"pr_description": "' + HI + LO + '", "ok": true, "n": null}', BOOK, id="json-valid-pair"),
        pytest.param('{"pr_description": "x ' + HI + ' y", "ok": true, "n": null}', LONE_EXPECTED, id="json-lone"),
        pytest.param('{"pr_description": "' + BOOK + '"}', BOOK, id="control-real-emoji"),
    ],
)
def test_parse_from_string_representation_sanitizes_surrogates(text, expected):
    result = parse_from_string_representation(text)

    _assert_encodable(result)
    assert result["pr_description"] == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        pytest.param('"' + HI + LO + '"', BOOK, id="str-valid-pair"),
        pytest.param('"x ' + HI + ' y"', LONE_EXPECTED, id="str-lone"),
        pytest.param('{"k": "' + HI + LO + '"}', {"k": BOOK}, id="dict-valid-pair"),
        pytest.param('{"k": "x ' + HI + ' y"}', {"k": LONE_EXPECTED}, id="dict-lone"),
        pytest.param('"' + BOOK + '"', BOOK, id="control-real-emoji"),
    ],
)
def test_convert_value_sanitizes_surrogates(value, expected):
    result = convert_value(value)

    _assert_encodable(result)
    assert result == expected
