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

import markdown
from pygments import highlight
from pygments.lexers import JsonLexer
from pygments.formatters import HtmlFormatter

import io
import json
import zipfile
from unittest.mock import patch
from typing import Dict

from codemie.core.utils import (
    calculate_token_cost,
    extract_text_from_llm_output,
    format_file_size,
    format_json_content,
    format_markdown_content,
    append_random_suffix,
    generate_zip,
    sanitize_string,
    slugify,
    unpack_json_strings,
)
from codemie.configs.llm_config import CostConfig


@pytest.mark.parametrize(
    "input_str, expected",
    [
        ("password: secret123", "password: ***"),
        ("pwd=mypass", "pwd=***"),
        ("pass : 1234", "pass : ***"),
        ("password:abc password:def", "password:*** password:***"),
    ],
)
def test_password_sanitization(input_str, expected):
    assert sanitize_string(input_str) == expected


@pytest.mark.parametrize(
    "input_str, expected",
    [
        ("username: admin", "username: ***"),
        ("user=john_doe", "user=***"),
        ("uname : alice", "uname : ***"),
    ],
)
def test_username_sanitization(input_str, expected):
    assert sanitize_string(input_str) == expected


@pytest.mark.parametrize(
    "input_str, expected",
    [
        ("IP: 192.168.1.1", "IP: [IP_ADDRESS]"),
        ("Server at 10.0.0.1 is down", "Server at [IP_ADDRESS] is down"),
    ],
)
def test_ip_address_sanitization(input_str, expected):
    assert sanitize_string(input_str) == expected


@pytest.mark.parametrize(
    "input_str, expected",
    [
        ("Email: user@example.com", "Email: [EMAIL]"),
        ("Contact: admin@test.co.uk", "Contact: [EMAIL]"),
        ("Invalid email: user@.com", "Invalid email: user@.com"),  # Should not match
    ],
)
def test_email_sanitization(input_str, expected):
    assert sanitize_string(input_str) == expected


@pytest.mark.parametrize(
    "input_str, expected",
    [
        ("api_key: abcd1234", "api_key: [API_KEY]"),
        ("access_token=xyz789", "access_token=[API_KEY]"),
    ],
)
def test_api_key_sanitization(input_str, expected):
    assert sanitize_string(input_str) == expected


@pytest.mark.parametrize(
    "input_str, expected",
    [
        ("CC: 1234 5678 9012 3456", "CC: [CREDIT_CARD]"),
        ("Card: 1234-5678-9012-3456", "Card: [CREDIT_CARD]"),
        ("Invalid: 123 456 789", "Invalid: 123 456 789"),  # Should not match
    ],
)
def test_credit_card_sanitization(input_str, expected):
    assert sanitize_string(input_str) == expected


def test_multiple_patterns():
    input_str = (
        "User: admin Pass: secret IP: 192.168.1.1 Email: user@example.com api_key: key123 CC: 1234-5678-9012-3456"
    )
    expected = "User: *** Pass: *** IP: [IP_ADDRESS] Email: [EMAIL] api_key: [API_KEY] CC: [CREDIT_CARD]"
    assert sanitize_string(input_str) == expected


@pytest.mark.parametrize(
    "input_str, expected",
    [
        ("PASSWORD: Secret123", "PASSWORD: ***"),
        ("Email: USER@EXAMPLE.COM", "Email: [EMAIL]"),
    ],
)
def test_case_insensitivity(input_str, expected):
    assert sanitize_string(input_str) == expected


def test_no_sensitive_data():
    input_str = "This is a normal string without any sensitive information."
    assert sanitize_string(input_str) == input_str


def test_string_input():
    """Test when input is a simple string."""
    assert extract_text_from_llm_output("hello") == "hello"
    assert extract_text_from_llm_output("") == ""


def test_list_of_dicts():
    """Test when input is a list containing dictionaries."""
    # Test with valid dictionary containing 'text' key
    assert extract_text_from_llm_output([{"text": "hello"}]) == "hello"

    # Test with dictionary missing 'text' key
    assert extract_text_from_llm_output([{"other": "value"}]) == ""

    # Test with multiple text blocks - joined in order
    assert extract_text_from_llm_output([{"text": "first"}, {"text": "second"}]) == "firstsecond"


def test_thinking_block_first_returns_text_block():
    """EPMCDME-17346: a leading non-text block must not hide the answer."""
    blocks = [{"type": "thinking", "thinking": "hm"}, {"type": "text", "text": "The answer"}]
    assert extract_text_from_llm_output(blocks) == "The answer"


def test_multiple_typed_text_blocks_are_joined():
    blocks = [{"type": "text", "text": "Hello "}, {"type": "text", "text": "world"}]
    assert extract_text_from_llm_output(blocks) == "Hello world"


def test_only_non_text_blocks_returns_empty():
    assert extract_text_from_llm_output([{"type": "tool_use", "name": "t", "input": {}}]) == ""
    assert extract_text_from_llm_output([{"type": "thinking", "thinking": "hm"}]) == ""


def test_single_typed_text_block_unchanged():
    assert extract_text_from_llm_output([{"type": "text", "text": "hello"}]) == "hello"


def test_return_last_selects_last_text_block():
    blocks = [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]
    assert extract_text_from_llm_output(blocks, return_last=True) == "b"


def test_return_last_skips_trailing_non_text_block():
    blocks = [{"type": "text", "text": "a"}, {"type": "tool_use", "name": "t", "input": {}}]
    assert extract_text_from_llm_output(blocks, return_last=True) == "a"


def test_mixed_list_leading_string_is_text():
    assert extract_text_from_llm_output(["Hello ", {"type": "text", "text": "world"}]) == "Hello world"


def test_mixed_list_trailing_non_dict_return_last():
    blocks = [{"type": "text", "text": "a"}, "b"]
    assert extract_text_from_llm_output(blocks, return_last=True) == "b"


def test_all_string_list_falls_through_to_str_of_list():
    assert extract_text_from_llm_output(["a", "b"]) == "['a', 'b']"


def test_return_last_with_only_non_text_blocks_returns_empty():
    assert extract_text_from_llm_output([{"type": "thinking", "text": "x"}], return_last=True) == ""


def test_other_text_bearing_block_type_is_kept():
    assert extract_text_from_llm_output([{"type": "output_text", "text": "answer"}]) == "answer"


@pytest.mark.parametrize(
    "llm_output, expected",
    [
        ([{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "hi"}], "hi"),
        ([{"type": "tool_use", "name": "t"}, {"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "ab"),
        ([{"type": "thinking", "thinking": "hmm"}], ""),
        ([], ""),
        ([{"type": "text"}], ""),
        ([{"text": "hello"}], "hello"),
        ("plain", "plain"),
        ([1, 2], "[1, 2]"),
    ],
)
def test_extract_text_multi_block(llm_output, expected):
    assert extract_text_from_llm_output(llm_output) == expected


def test_empty_list():
    """Test when input is an empty list."""
    assert extract_text_from_llm_output([]) == ""


def test_other_types():
    """Test when input is of other types."""
    # Test with number
    assert extract_text_from_llm_output(123) == "123"

    # Test with None
    assert extract_text_from_llm_output(None) == "None"

    # Test with boolean
    assert extract_text_from_llm_output(True) == "True"

    # Test with list of non-dictionaries
    assert extract_text_from_llm_output([1, 2, 3]) == "[1, 2, 3]"


def test_nested_structures():
    """Test when input has nested structures."""
    nested_dict = {"a": {"b": "c"}}
    assert extract_text_from_llm_output(nested_dict) == "{'a': {'b': 'c'}}"


def test_mixed_list():
    """Test when input is a list with mixed types."""
    mixed_list = [1, "two", {"three": 3}]
    assert extract_text_from_llm_output(mixed_list) == "[1, 'two', {'three': 3}]"


def test_generate_zip() -> None:
    files: Dict[str, str] = {
        "file1.txt": "This is the content of file 1.",
        "file2.txt": "This is the content of file 2.",
        "file3.txt": "This is the content of file 3.",
    }

    zip_content = b"".join(generate_zip(files))

    with zipfile.ZipFile(io.BytesIO(zip_content), 'r') as zip_file:
        assert set(zip_file.namelist()) == set(files.keys())

        for filename, expected_content in files.items():
            with zip_file.open(filename) as file:
                assert file.read().decode() == expected_content


def test_format_json_content():
    json_content = {"key": "value"}
    highlighted_json = format_json_content(json_content)

    assert isinstance(highlighted_json, str)
    assert highlight(json.dumps(json_content, indent=4), JsonLexer(), HtmlFormatter()) == highlighted_json


def test_format_markdown_content():
    markdown_text = "# Heading\n\nThis is a paragraph."
    html_content = format_markdown_content(markdown_text)

    assert isinstance(html_content, str)
    assert markdown.markdown(markdown_text) == html_content


@pytest.mark.parametrize(
    "input_string, expected_output",
    [
        # Valid JSON objects should be parsed
        ('{"nested": {"inner": "value"}}', {"nested": {"inner": "value"}}),
        ('{"empty": {}}', {"empty": {}}),
        # Valid JSON arrays should be parsed
        ('[[1, 2], [3, 4]]', [[1, 2], [3, 4]]),
        ('[{"id": 1}, {"id": 2}]', [{"id": 1}, {"id": 2}]),
        ('[]', []),
        # Primitive JSON values should remain as strings (not parsed)
        ('42', '42'),
        ('null', 'null'),
        # Non-string, non-dict, non-list values should pass through unchanged
        (3.14, 3.14),
        (True, True),
        (None, None),
        # Non-JSON strings should remain unchanged
        ('not json', 'not json'),
        ('{invalid json}', '{invalid json}'),
        ('"[incomplete', '"[incomplete'),
        ('', ''),
        # Malformed JSON should remain as strings
        ('{"key": }', '{"key": }'),
        ('{{"nested": "broken"', '{{"nested": "broken"'),
    ],
)
def test_unpack_json_strings_string_input(input_string, expected_output):
    """Test unpack_json_strings with various string inputs."""
    result = unpack_json_strings(input_string)
    assert result == expected_output
    assert type(result) is type(expected_output)


@pytest.mark.parametrize(
    "input_dict, expected_dict",
    [
        # Mixed dictionary with JSON and non-JSON strings
        ({"json": '["hello"]', "text": "not json", "num": 42}, {"json": ["hello"], "text": "not json", "num": 42}),
        # Dictionary with empty and malformed JSON
        ({"empty": "", "broken": "{invalid}", "valid": '[]'}, {"empty": "", "broken": "{invalid}", "valid": []}),
        # Nested dictionary processing
        ({"outer": '{"inner": "[1, 2]"}'}, {"outer": {"inner": [1, 2]}}),
        # Dictionary with non-string values
        (
            {"string": '[1]', "number": 42, "boolean": True, "none": None},
            {"string": [1], "number": 42, "boolean": True, "none": None},
        ),
        # Empty dictionary
        ({}, {}),
        # Mixed list with JSON and non-JSON strings
        (['["hello"]', 'not json', 42, True], [['hello'], 'not json', 42, True]),
        # List with malformed JSON
        (['[]', '{broken}', 'text'], [[], '{broken}', 'text']),
        # Empty list
        ([], []),
        # Nested list processing
        (['["[1, 2]"]'], [[[1, 2]]]),
        # List with various data types
        (['["json string"]', None, 42, True, "regular string"], [["json string"], None, 42, True, "regular string"]),
    ],
)
def test_unpack_json_strings_dict_input(input_dict, expected_dict):
    """Test unpack_json_strings with dictionary inputs."""
    result = unpack_json_strings(input_dict)
    assert result == expected_dict


@pytest.mark.parametrize(
    "input_structure, expected_structure",
    [
        # Complex nested structure from the docstring example
        ({'a': '[1, 2, 3]', 'b': '{"c": "d"}', 'e': 'not json'}, {'a': [1, 2, 3], 'b': {'c': 'd'}, 'e': 'not json'}),
        # Mixed complex structure
        (
            {
                'users': '[{"name": "Alice", "data": "{\\"age\\": 25}"}, {"name": "Bob"}]',
                'meta': '{"count": "2", "active": "true"}',
                'config': 'not json data',
            },
            {
                'users': [{'name': 'Alice', 'data': {'age': 25}}, {'name': 'Bob'}],
                'meta': {'count': '2', 'active': 'true'},
                'config': 'not json data',
            },
        ),
        # List containing dictionaries with JSON strings
        (
            [
                {'data': '["item1", "item2"]', 'meta': '{"type": "list"}'},
                'plain string',
                {'nested': '{"deep": "{\\"value\\": 42}"}'},
            ],
            [
                {'data': ['item1', 'item2'], 'meta': {'type': 'list'}},
                'plain string',
                {'nested': {'deep': {'value': 42}}},
            ],
        ),
    ],
)
def test_unpack_json_strings_complex_structures(input_structure, expected_structure):
    """Test unpack_json_strings with complex nested structures."""
    result = unpack_json_strings(input_structure)
    assert result == expected_structure


def test_unpack_json_strings_edge_cases():
    """Test edge cases and special scenarios for unpack_json_strings."""

    # Test with whitespace in JSON
    result = unpack_json_strings({'data': ' { "key" : "value" } '})
    assert result == {'data': {'key': 'value'}}

    # Test with unicode characters
    result = unpack_json_strings({'unicode': '{"message": "Hello 🌍"}'})
    assert result == {'unicode': {'message': 'Hello 🌍'}}

    # Test JSON string containing escaped quotes
    result = unpack_json_strings({'escaped': '{"quote": "He said \\"Hello\\""}'})
    assert result == {'escaped': {'quote': 'He said "Hello"'}}


@pytest.mark.parametrize(
    "input_tokens, output_tokens, cached_tokens, input_cost, output_cost, cache_cost, expected_total, expected_cached",
    [
        # No caching
        (1000, 500, 0, 0.000003, 0.000015, 0.0000003, 0.0105, 0.0),
        # With caching - Claude 3.7 rates
        (1000, 500, 800, 0.000003, 0.000015, 0.0000003, 0.00834, 0.00024),
        # All tokens cached
        (1000, 0, 1000, 0.000003, 0.000015, 0.0000003, 0.0003, 0.0003),
        # No cache cost configured (legacy model) - prompt: (1000-100)*0.000003=0.0027, output: 500*0.000015=0.0075
        (1000, 500, 100, 0.000003, 0.000015, None, 0.0102, 0.0),
        # GPT-4.1 rates with caching - prompt: (2000-500)*0.0000005=0.00075, output: 1000*0.0000015=0.0015, cache: 500*0.00000025=0.000125
        (2000, 1000, 500, 0.0000005, 0.0000015, 0.00000025, 0.002375, 0.000125),
    ],
)
def test_calculate_token_cost_with_caching(
    input_tokens, output_tokens, cached_tokens, input_cost, output_cost, cache_cost, expected_total, expected_cached
):
    """Test calculate_token_cost returns correct tuple (total_cost, cached_cost, cache_creation_cost)."""
    cost_config = CostConfig(
        input=input_cost,
        output=output_cost,
        cache_read_input_token_cost=cache_cost,
    )

    total_cost, cached_cost, cache_creation_cost = calculate_token_cost(
        llm_model="test-model",
        cost_config=cost_config,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
    )

    assert abs(total_cost - expected_total) < 0.000001, f"Expected total {expected_total}, got {total_cost}"
    assert abs(cached_cost - expected_cached) < 0.000001, f"Expected cached {expected_cached}, got {cached_cost}"
    assert cache_creation_cost == 0.0, f"Expected cache_creation_cost 0.0, got {cache_creation_cost}"


def test_calculate_token_cost_with_batch_costs():
    """Test calculate_token_cost includes batch costs in total but not in cached cost."""
    cost_config = CostConfig(
        input=0.000003,
        output=0.000015,
        input_cost_per_token_batches=0.0000001,
        output_cost_per_token_batches=0.0000002,
        cache_read_input_token_cost=0.0000003,
    )

    total_cost, cached_cost, cache_creation_cost = calculate_token_cost(
        llm_model="claude-3-7",
        cost_config=cost_config,
        input_tokens=1000,
        output_tokens=500,
        cached_tokens=800,
    )

    # Prompt tokens = 1000 - 800 = 200
    # Prompt cost = 200 * (0.000003 + 0.0000001) = 0.00062
    # Output cost = 500 * (0.000015 + 0.0000002) = 0.0076
    # Cached cost = 800 * 0.0000003 = 0.00024
    # Total = 0.00062 + 0.0076 + 0.00024 = 0.00846
    expected_total = 0.00846
    expected_cached = 0.00024

    assert abs(total_cost - expected_total) < 0.000001
    assert abs(cached_cost - expected_cached) < 0.000001


def test_calculate_token_cost_zero_tokens():
    """Test calculate_token_cost with zero tokens."""
    cost_config = CostConfig(
        input=0.000003,
        output=0.000015,
        cache_read_input_token_cost=0.0000003,
    )

    total_cost, cached_cost, cache_creation_cost = calculate_token_cost(
        llm_model="test-model",
        cost_config=cost_config,
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
    )

    assert total_cost == 0.0
    assert cached_cost == 0.0
    assert cache_creation_cost == 0.0


def test_calculate_token_cost_openai_superset_input_subtracts_cache_buckets():
    """OpenAI-compatible responses report input_tokens as prompt + cache_read + cache_creation.

    Regression for EPMCDME-14230: the previous branch treated any response with
    cache_creation_tokens > 0 as Claude-native and used input_tokens as prompt.
    That double-counted cache_read tokens at the full input rate for OpenAI-format
    responses coming through /chat/completions or /responses.
    """
    cost_config = CostConfig(
        input=0.000015,
        output=0.000075,
        cache_read_input_token_cost=0.0000015,
        cache_creation_input_token_cost=0.00001875,
    )

    # Real ES sample (request_id 481b3e34-...): claude-opus, /chat/completions,
    # input_tokens is a superset — real prompt is only 2 tokens.
    total_cost, cached_cost, cache_creation_cost = calculate_token_cost(
        llm_model="claude-opus-4-6",
        cost_config=cost_config,
        input_tokens=116_897,
        output_tokens=112,
        cached_tokens=12_784,
        cache_creation_tokens=104_111,
    )

    real_prompt = 116_897 - 12_784 - 104_111
    expected_total = real_prompt * 0.000015 + 12_784 * 0.0000015 + 104_111 * 0.00001875 + 112 * 0.000075
    assert abs(total_cost - expected_total) < 1e-9
    assert abs(cached_cost - 12_784 * 0.0000015) < 1e-9
    assert abs(cache_creation_cost - 104_111 * 0.00001875) < 1e-9


def test_calculate_token_cost_anthropic_native_input_is_pure_prompt():
    """Anthropic-native /v1/messages reports input_tokens as real prompt only."""
    cost_config = CostConfig(
        input=0.000003,
        output=0.000015,
        cache_read_input_token_cost=0.0000003,
        cache_creation_input_token_cost=0.00000375,
    )

    # Real ES sample: /v1/messages, input=2 is pure prompt; cache_creation huge.
    total_cost, cached_cost, cache_creation_cost = calculate_token_cost(
        llm_model="claude-sonnet-5",
        cost_config=cost_config,
        input_tokens=2,
        output_tokens=2236,
        cached_tokens=0,
        cache_creation_tokens=39_878,
    )

    expected_total = 2 * 0.000003 + 0 * 0.0000003 + 39_878 * 0.00000375 + 2236 * 0.000015
    assert abs(total_cost - expected_total) < 1e-9


def test_calculate_token_cost_langchain_no_cache_creation_still_subtracts_cache():
    """Legacy LangChain format: cache_creation=0 and input_tokens includes cached."""
    cost_config = CostConfig(
        input=0.000001,
        output=0.000005,
        cache_read_input_token_cost=0.0000001,
    )

    total_cost, cached_cost, cache_creation_cost = calculate_token_cost(
        llm_model="gpt-x",
        cost_config=cost_config,
        input_tokens=1000,
        output_tokens=50,
        cached_tokens=800,
        cache_creation_tokens=0,
    )

    expected_total = 200 * 0.000001 + 800 * 0.0000001 + 50 * 0.000005
    assert abs(total_cost - expected_total) < 1e-9
    assert cache_creation_cost == 0.0


def test_calculate_token_cost_cache_writes_without_write_price_use_input_price():
    """No cache_creation_input_token_cost: writes are priced at the input price, never free."""
    cost_config = CostConfig(input=0.000003, output=0.000015, cache_read_input_token_cost=0.0000003)

    total_cost, cached_cost, cache_creation_cost = calculate_token_cost(
        llm_model="claude",
        cost_config=cost_config,
        input_tokens=10050,
        output_tokens=20,
        cached_tokens=9000,
        cache_creation_tokens=1000,
    )

    assert cache_creation_cost == pytest.approx(1000 * 0.000003)
    assert cached_cost == pytest.approx(9000 * 0.0000003)
    # Same total as when the writes were left inside input: 1050 tokens at the input price
    assert total_cost == pytest.approx(1050 * 0.000003 + 9000 * 0.0000003 + 20 * 0.000015)


def test_calculate_token_cost_returns_tuple():
    """Test that calculate_token_cost returns a tuple, not a single value."""
    cost_config = CostConfig(
        input=0.000003,
        output=0.000015,
        cache_read_input_token_cost=0.0000003,
    )

    result = calculate_token_cost(
        llm_model="test-model",
        cost_config=cost_config,
        input_tokens=100,
        output_tokens=50,
        cached_tokens=10,
    )

    assert isinstance(result, tuple)
    assert len(result) == 3
    assert isinstance(result[0], float)  # total_cost
    assert isinstance(result[1], float)  # cached_tokens_cost
    assert isinstance(result[2], float)  # cache_creation_tokens_cost


def test_append_random_suffix_appends_suffix():
    result = append_random_suffix("my-slug")
    assert result.startswith("my-slug_")
    suffix = result[len("my-slug_") :]
    assert len(suffix) == 15
    assert suffix.islower()
    assert suffix.isalpha()


def test_append_random_suffix_suffix_is_random():
    result1 = append_random_suffix("my-slug")
    result2 = append_random_suffix("my-slug")
    assert result1 != result2


def test_append_random_suffix_empty_base():
    result = append_random_suffix("")
    assert result.startswith("_")
    assert len(result) == 16


@pytest.mark.parametrize(
    "value, expected",
    [
        ("Knowledge Companion", "knowledge-companion"),
        ("  Team_SKILL: v2!!  ", "team-skill-v2"),
        ("Already-Slugged", "already-slugged"),
        ("Multiple   spaces__and--dashes", "multiple-spaces-and-dashes"),
        ("MiXeD CaSe 123", "mixed-case-123"),
        ("", ""),
        ("***", ""),
        ("Только кириллица", ""),
    ],
)
def test_slugify(value, expected):
    assert slugify(value) == expected


def test_slugify_matches_to_skill_slug():
    # to_skill_slug now delegates to slugify; keep them in lock-step.
    from codemie.service.skill_event_service import to_skill_slug

    for value in ["  Team_SKILL: v2!!  ", "Knowledge Companion", ""]:
        assert slugify(value) == to_skill_slug(value)


class TestFormatFileSize:
    @pytest.mark.parametrize(
        "size_bytes, expected",
        [
            (0, "0 B"),
            (512, "512 B"),
            (1023, "1023 B"),
            (1024, "1 KB"),
            (1536, "1 KB"),
            (1024 * 1024, "1 MB"),
            (10 * 1024 * 1024, "10 MB"),
            (100 * 1024 * 1024, "100 MB"),
            (1024 * 1024 * 1024, "1 GB"),
            (1024 * 1024 * 1024 * 1024, "1 TB"),
        ],
    )
    def test_format_file_size(self, size_bytes, expected):
        assert format_file_size(size_bytes) == expected


def test_calculate_token_cost_uses_the_uncached_input_split():
    """calculate_token_cost and the Langfuse usage split share one rule, so a fix to it reaches both."""
    from codemie.core import utils

    with patch.object(utils, "uncached_input_tokens", return_value=7) as split:
        total, _, _ = utils.calculate_token_cost("m", CostConfig(input=1.0, output=0.0), 10050, 0, 9000, 1000)
    split.assert_called_once_with(10050, 9000, 1000)
    assert total == pytest.approx(7 + 1000)
