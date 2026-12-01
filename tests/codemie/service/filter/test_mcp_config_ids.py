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

from codemie.core.exceptions import ValidationException
from codemie.service.filter.mcp_config_ids import normalize_mcp_config_ids


@pytest.mark.parametrize("value", [None, ""])
def test_absent_value_means_no_filter(value):
    assert normalize_mcp_config_ids(value) is None


def test_empty_list_means_no_filter():
    assert normalize_mcp_config_ids([]) is None


@pytest.mark.parametrize("value", [[""], ["  "], [" ", ""]])
def test_list_of_only_blanks_matches_nothing(value):
    assert normalize_mcp_config_ids(value) == [""]


def test_bare_string_becomes_one_element_list():
    assert normalize_mcp_config_ids(" a ") == ["a"]


def test_empty_string_means_no_filter():
    assert normalize_mcp_config_ids("") is None


def test_blank_string_matches_nothing():
    assert normalize_mcp_config_ids("   ") == [""]


def test_cap_of_400_ids_is_allowed():
    ids = [f"id-{i}" for i in range(400)]
    assert normalize_mcp_config_ids(ids) == ids


def test_more_than_400_ids_raises():
    with pytest.raises(ValidationException, match="Invalid mcp_config_ids format"):
        normalize_mcp_config_ids([f"id-{i}" for i in range(401)])


def test_cap_counts_distinct_ids_after_normalisation():
    ids = [f"id-{i}" for i in range(400)]
    assert normalize_mcp_config_ids(ids + ids + [" "]) == ids


def test_list_is_returned_stripped_and_deduplicated_in_order():
    assert normalize_mcp_config_ids(["b", " a ", "b", "a"]) == ["b", "a"]


def test_unknown_ids_are_kept():
    assert normalize_mcp_config_ids(["no-such-id"]) == ["no-such-id"]


@pytest.mark.parametrize("value", [5, {"a": 1}, ["a", 1], [None], 1.5, True])
def test_invalid_shape_raises_validation_exception(value):
    with pytest.raises(ValidationException, match="Invalid mcp_config_ids format"):
        normalize_mcp_config_ids(value)
