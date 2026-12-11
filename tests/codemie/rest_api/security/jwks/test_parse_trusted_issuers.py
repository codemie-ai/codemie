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

"""Unit tests for the shared parse_trusted_issuers helper."""

from __future__ import annotations

import json

import pytest

from codemie.rest_api.security.jwks.runtime import parse_trusted_issuers

SETTING = "X"
GATEWAY_KEYS = {"kind", "issuer", "jwks_uri", "discovery_url"}


def _item(issuer: str = "https://idp.example", **extra) -> dict:
    return {"kind": "k", "issuer": issuer, "jwks_uri": "https://idp.example/jwks", **extra}


class TestParseTrustedIssuers:
    def test_returns_item_dicts(self):
        items = [_item("https://a"), _item("https://b")]
        assert parse_trusted_issuers(json.dumps(items), SETTING, allowed_keys=GATEWAY_KEYS) == items

    def test_open_set_passes_any_keys(self):
        items = [_item(audience="aud", extra_key=1)]
        assert parse_trusted_issuers(json.dumps(items), SETTING) == items

    @pytest.mark.parametrize(
        "raw",
        [
            json.dumps([_item(bogus=1)]),
            json.dumps([_item("https://a"), _item("https://a")]),
            json.dumps({"issuer": "x"}),
            "{not json",
            json.dumps(["str"]),
            "[]",
            "",
            None,
            "   ",
        ],
    )
    def test_invalid_raises_value_error_naming_setting(self, raw):
        with pytest.raises(ValueError, match=SETTING):
            parse_trusted_issuers(raw, SETTING, allowed_keys=GATEWAY_KEYS)

    def test_extra_key_error_names_key_not_value(self):
        with pytest.raises(ValueError) as exc:
            parse_trusted_issuers(json.dumps([_item(bogus="secret-value")]), SETTING, allowed_keys=GATEWAY_KEYS)
        assert "bogus" in str(exc.value)
        assert "secret-value" not in str(exc.value)


@pytest.mark.parametrize("issuer", [["https://idp.example"], {"a": 1}, 5, "", None])
def test_non_string_or_empty_issuer_raises_value_error_naming_the_setting(issuer):
    with pytest.raises(ValueError, match="NAMED_SETTING"):
        parse_trusted_issuers(json.dumps([_item(issuer=issuer)]), "NAMED_SETTING")
