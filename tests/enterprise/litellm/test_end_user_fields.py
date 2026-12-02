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

import json

import pytest

from codemie.enterprise.litellm.end_user_fields import is_form_media_type, strip_end_user_fields

DEEPLY_NESTED = "[" * 100_000 + "]" * 100_000


def _decode_string_metadata(body: dict) -> dict:
    decoded = dict(body)
    for parent in ("metadata", "litellm_metadata"):
        if isinstance(decoded.get(parent), str):
            decoded[parent] = ("json-string", json.loads(decoded[parent]))
    return decoded


class TestStripEndUserFields:
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            ({"model": "m", "user": "u"}, {"model": "m"}),
            ({"model": "m", "safety_identifier": "s"}, {"model": "m"}),
            (
                {"model": "m", "metadata": {"user_id": "u", "trace": "t"}},
                {"model": "m", "metadata": {"trace": "t"}},
            ),
            (
                {"model": "m", "litellm_metadata": {"user": "u", "tags": ["a"]}},
                {"model": "m", "litellm_metadata": {"tags": ["a"]}},
            ),
            (
                {"model": "m", "metadata": json.dumps({"user_id": "u", "trace": "t"})},
                {"model": "m", "metadata": json.dumps({"trace": "t"})},
            ),
            (
                {"model": "m", "litellm_metadata": json.dumps({"user": "u", "tags": ["a"]})},
                {"model": "m", "litellm_metadata": json.dumps({"tags": ["a"]})},
            ),
        ],
        ids=[
            "user",
            "safety_identifier",
            "metadata_user_id",
            "litellm_metadata_user",
            "string_metadata_user_id",
            "string_litellm_metadata_user",
        ],
    )
    def test_strip_end_user_fields(self, body, expected):
        result = strip_end_user_fields(json.dumps(body).encode())

        assert _decode_string_metadata(json.loads(result)) == _decode_string_metadata(expected)

    @pytest.mark.parametrize(
        "body",
        [
            b"not json",
            b"[1,2]",
            b'{"model":"m"}',
            b'{"metadata":"{bad"}',
            b'{"metadata":"[1, 2]"}',
            b'{"metadata":null}',
            DEEPLY_NESTED.encode(),
        ],
        ids=[
            "not_json",
            "list",
            "no_end_user",
            "unparsable_metadata",
            "list_metadata",
            "null_metadata",
            "too_deeply_nested",
        ],
    )
    def test_strip_end_user_fields_passthrough(self, body):
        assert strip_end_user_fields(body) == body

    def test_too_deeply_nested_string_metadata_is_left_as_sent(self):
        body = {"model": "m", "user": "u", "metadata": DEEPLY_NESTED}

        result = json.loads(strip_end_user_fields(json.dumps(body).encode()))

        assert result == {"model": "m", "metadata": DEEPLY_NESTED}


class TestIsFormMediaType:
    @pytest.mark.parametrize(
        "content_type",
        [
            "application/x-www-form-urlencoded",
            "multipart/form-data; boundary=----abc",
            "Multipart/Form-Data",
            " APPLICATION/X-WWW-FORM-URLENCODED ; charset=utf-8",
        ],
    )
    def test_form_media_types_match(self, content_type):
        assert is_form_media_type(content_type) is True

    @pytest.mark.parametrize(
        "content_type",
        [None, "", "application/json", "text/plain", "application/x-www-form-urlencoded-extra", "form-data"],
    )
    def test_other_media_types_do_not_match(self, content_type):
        assert is_form_media_type(content_type) is False
