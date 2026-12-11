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

"""The display-only request preview of an approval card."""

from typing import Any

import pytest

from codemie.service.integration_gateway.request_preview import PREVIEW_BODY_BYTES, request_preview
from codemie.core.text_redaction import redact_url

URL = "https://gitlab.example.com/api/v4/projects/1/issues?title=secret"
SHOWN = redact_url(URL)
EURO = "€"
PUSH_TYPE = "application/x-git-receive-pack-request"
SECRETS_BODY = (
    '{"a": "Bearer abcdef.ghi", "g": "glpat-' + "x" * 20 + '", "h": "ghp_abc", "p": "github_pat_abc",'
    ' "s": "sk-' + "s" * 20 + '", "u": "https://user:pw@h.example/x"}'
)
MASKED_BODY = '{"a": "Bearer ***", "g": "***", "h": "***", "p": "***", "s": "***", "u": "https://h.example/x"}'
STRADDLE_AT = PREVIEW_BODY_BYTES - 10
STRADDLE = "a" * STRADDLE_AT + " sk-" + "b" * 40


def _a(n: int) -> bytes:
    return b"a" * n


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(
            ("POST", URL, None, b"{}", True, False),
            {"method": "POST", "url": SHOWN, "body": "{}", "body_bytes": 2},
            id="no_content_type_no_headers",
        ),
        pytest.param(
            ("POST", URL, "Application/JSON", b"{}", True, False),
            {
                "method": "POST",
                "url": SHOWN,
                "headers": {"content-type": "Application/JSON"},
                "body": "{}",
                "body_bytes": 2,
            },
            id="only_content_type_header",
        ),
        pytest.param(
            ("POST", URL, PUSH_TYPE, b"0000", True, True),
            {
                "method": "POST",
                "url": SHOWN,
                "headers": {"content-type": PUSH_TYPE},
                "body_binary": True,
                "body_bytes": 4,
            },
            id="push_has_type_and_size_and_no_body",
        ),
        pytest.param(
            ("POST", URL, PUSH_TYPE, b"0000", False, True),
            {
                "method": "POST",
                "url": SHOWN,
                "headers": {"content-type": PUSH_TYPE},
                "body_binary": True,
                "body_truncated": True,
            },
            id="partial_push_has_type_and_no_size",
        ),
        pytest.param(
            ("POST", URL, "application/json", SECRETS_BODY.encode(), True, False),
            {
                "method": "POST",
                "url": SHOWN,
                "headers": {"content-type": "application/json"},
                "body": MASKED_BODY,
                "body_bytes": len(SECRETS_BODY.encode()),
            },
            id="json_body_tokens_and_userinfo_masked",
        ),
        pytest.param(
            ("POST", URL, None, STRADDLE.encode(), True, False),
            {"method": "POST", "url": SHOWN, "body": "a" * STRADDLE_AT + " ***", "body_bytes": len(STRADDLE)},
            id="token_straddling_the_cap_masked_whole",
        ),
        pytest.param(
            ("POST", URL, None, ("中" * 3000).encode(), True, False),
            {"method": "POST", "url": SHOWN, "body": "中" * 2730, "body_bytes": 9000, "body_truncated": True},
            id="cjk_body_cut_on_a_char_boundary",
        ),
        pytest.param(
            ("POST", URL, "application/json", b"{}", False, False),
            {
                "method": "POST",
                "url": SHOWN,
                "headers": {"content-type": "application/json"},
                "body_truncated": True,
            },
            id="partial_body_flagged_without_body",
        ),
        pytest.param(
            ("POST", URL, None, _a(PREVIEW_BODY_BYTES), True, False),
            {"method": "POST", "url": SHOWN, "body": "a" * PREVIEW_BODY_BYTES, "body_bytes": PREVIEW_BODY_BYTES},
            id="complete_body_at_cap_is_whole",
        ),
        pytest.param(
            ("POST", URL, None, _a(9000), True, False),
            {
                "method": "POST",
                "url": SHOWN,
                "body": "a" * PREVIEW_BODY_BYTES,
                "body_bytes": 9000,
                "body_truncated": True,
            },
            id="complete_body_over_cap_cut_to_8kib",
        ),
        pytest.param(
            ("POST", URL, None, _a(PREVIEW_BODY_BYTES - 1) + EURO.encode(), True, False),
            {
                "method": "POST",
                "url": SHOWN,
                "body": "a" * (PREVIEW_BODY_BYTES - 1),
                "body_bytes": PREVIEW_BODY_BYTES + 2,
                "body_truncated": True,
            },
            id="cap_inside_multibyte_char_drops_it",
        ),
        pytest.param(
            ("POST", URL, None, b"ab\xff\xfecd", True, False),
            {"method": "POST", "url": SHOWN, "body_binary": True, "body_bytes": 6},
            id="invalid_utf8_is_binary_with_size",
        ),
        pytest.param(
            ("POST", URL, None, b"ab" + EURO.encode()[:2], True, False),
            {"method": "POST", "url": SHOWN, "body_binary": True, "body_bytes": 4},
            id="uncut_body_ending_mid_char_is_binary",
        ),
        pytest.param(
            ("POST", URL, None, b"a\x00b", True, False),
            {"method": "POST", "url": SHOWN, "body": "a\ufffdb", "body_bytes": 3},
            id="nul_is_replaced_so_jsonb_accepts_it",
        ),
        pytest.param(
            ("POST", URL, None, b"", True, False),
            {"method": "POST", "url": SHOWN},
            id="empty_body_omitted",
        ),
        pytest.param(
            ("GET", "https://user:pw@gitlab.example.com/x?k=v", None, b"", True, False),
            {"method": "GET", "url": "https://gitlab.example.com/x?k=***"},
            id="url_is_masked_redact_url_form",
        ),
    ],
)
def test_request_preview_rules(args: tuple[Any, ...], expected: dict[str, Any]) -> None:
    assert request_preview(*args) == expected
