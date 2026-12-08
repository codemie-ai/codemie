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

from codemie.core.token_cost import cache_write_tokens, uncached_input_tokens


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"cache_creation": 1000}, 1000),
        ({"cache_creation": 0, "ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 500}, 1500),
        ({"cache_creation": 700, "ephemeral_5m_input_tokens": 1000}, 700),
        ({"cache_creation": None, "ephemeral_5m_input_tokens": None, "ephemeral_1h_input_tokens": 300}, 300),
        ({}, 0),
        (None, 0),
        ({"cache_creation": "bad", "ephemeral_5m_input_tokens": "1000"}, 1000),
    ],
    ids=["plain", "ephemeral_sum", "plain_wins", "none_values", "empty", "no_details", "malformed_values"],
)
def test_cache_write_tokens(details, expected):
    assert cache_write_tokens(details) == expected


@pytest.mark.parametrize(
    ("input_tokens", "read", "write", "expected"),
    [
        (10050, 9000, 1000, 50),  # superset (OpenAI-compatible / langchain_anthropic)
        (50, 9000, 1000, 50),  # already uncached (Bedrock)
        (10000, 9000, 1000, 0),  # all from cache
    ],
)
def test_uncached_input_tokens(input_tokens, read, write, expected):
    assert uncached_input_tokens(input_tokens, read, write) == expected
