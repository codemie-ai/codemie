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

"""TransformNode reads user_input as JSON itself; the decoded values must be UTF-8 encodable."""

from unittest.mock import MagicMock

from codemie.workflows.nodes.transform_node import TransformNode

BOOK = chr(0x1F4DA)
REPL = chr(0xFFFD)
HI = r"\ud83d"
LO = r"\udcda"


def _extract(user_input):
    return TransformNode._extract_from_user_input(MagicMock(), {"user_input": user_input}, {})


def test_lone_surrogate_escape_in_user_input_is_replaced():
    result = _extract('{"pr_description": "x ' + HI + ' y"}')

    result["pr_description"].encode("utf-8")
    assert result["pr_description"] == "x " + REPL + " y"


def test_nested_values_are_sanitized():
    result = _extract('{"a": {"b": ["' + HI + '", 1, null]}}')

    result["a"]["b"][0].encode("utf-8")
    assert result["a"]["b"] == [REPL, 1, None]


def test_valid_escaped_pair_stays_the_emoji():
    """Control: json.loads already re-pairs a valid pair, so this passes before and after."""
    result = _extract('{"pr_description": "' + HI + LO + '"}')

    assert result["pr_description"] == BOOK


def test_invalid_json_and_non_dict_are_ignored():
    assert _extract("not json") == {}
    assert _extract("[1, 2]") == {}
