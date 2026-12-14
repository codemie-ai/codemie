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

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie_tools.core.project_management.confluence.utils import (
    validate_creds,
    validate_url,
    prepare_page_payload,
    parse_payload_params,
)


# Both URL and credentials absent (combined message).
URL_MISSING_MSG = "Confluence URL and credentials are missing. You should provide them in 'Integrations'."
# URL absent while credentials are configured, and the origin/main URL check (validate_url).
URL_ONLY_MSG = "Confluence URL is required. You should provide Confluence credentials in 'Integrations'."


def _confluence(url="https://confluence.example.com"):
    confluence_mock = MagicMock()
    confluence_mock.url = url
    return confluence_mock


class TestValidateConfluenceCreds:
    def test_valid_creds(self):
        # This should not raise an exception
        validate_creds(_confluence(), token="tok")

    def test_empty_url(self):
        with pytest.raises(ToolException) as exc:
            validate_creds(_confluence(url=""), token="tok")
        assert str(exc.value) == URL_ONLY_MSG

    def test_none_url(self):
        with pytest.raises(ToolException) as exc:
            validate_creds(_confluence(url=None), token="tok")
        assert str(exc.value) == URL_ONLY_MSG

    def test_empty_url_with_username_only_gets_url_message(self):
        with pytest.raises(ToolException) as exc:
            validate_creds(_confluence(url=""), cloud=True, token=None, username="user@example.com")
        assert str(exc.value) == URL_ONLY_MSG

    def test_empty_url_without_any_credentials_gets_combined_message(self):
        with pytest.raises(ToolException) as exc:
            validate_creds(_confluence(url=""), token=None)
        assert str(exc.value) == URL_MISSING_MSG

    def test_url_checked_before_token(self):
        with pytest.raises(ToolException) as exc:
            validate_creds(_confluence(url=""), token="")
        assert str(exc.value) == URL_MISSING_MSG

    def test_empty_token_does_not_raise_for_anonymous_read(self):
        # Integrations with only a URL (anonymous-read Confluence) must still be usable.
        validate_creds(_confluence(), token="")

    def test_none_token_does_not_raise_for_anonymous_read(self):
        validate_creds(_confluence(), token=None)

    def test_cloud_empty_username_does_not_raise(self):
        validate_creds(_confluence(), cloud=True, token="tok", username="")

    def test_cloud_none_username_does_not_raise(self):
        validate_creds(_confluence(), cloud=True, token="tok", username=None)

    def test_oauth_empty_token_does_not_raise(self):
        validate_creds(_confluence(), oauth=True, token="")

    def test_oauth_empty_username_does_not_raise(self):
        validate_creds(_confluence(), oauth=True, cloud=True, token="tok", username="")

    def test_oauth_still_requires_url(self):
        with pytest.raises(ToolException) as exc:
            validate_creds(_confluence(url=""), oauth=True)
        assert str(exc.value) == URL_ONLY_MSG


class TestValidateUrl:
    """validate_url is the origin/main URL-only check, used by the Integrations test."""

    def test_valid_url_passes_without_credentials(self):
        validate_url(_confluence())  # no token, no username: URL check only

    def test_empty_url_raises_origin_main_message(self):
        with pytest.raises(ToolException) as exc:
            validate_url(_confluence(url=""))
        assert str(exc.value) == URL_ONLY_MSG

    def test_none_url_raises_origin_main_message(self):
        with pytest.raises(ToolException) as exc:
            validate_url(_confluence(url=None))
        assert str(exc.value) == URL_ONLY_MSG

    def test_pat_without_username_does_not_raise(self):
        validate_creds(_confluence(), cloud=False, token="tok", username=None)

    def test_cloud_pat_token_passed_explicitly_does_not_raise(self):
        # Cloud PAT: the token argument carries the credential (config.token), so no token-missing error
        validate_creds(_confluence(), cloud=True, token="tok", username="user@example.com")


class TestPreparePagePayload:
    def test_convert_markdown_to_html(self):
        payload = {
            "body": {
                "storage": {
                    "value": "# Heading\n\nThis is a paragraph with **bold** text.",
                    "representation": "storage",
                }
            }
        }

        result = prepare_page_payload(payload)

        # Check that markdown was converted to HTML
        assert "<h1>Heading</h1>" in result["body"]["storage"]["value"]
        assert "<strong>bold</strong>" in result["body"]["storage"]["value"]

    def test_no_body_field(self):
        payload = {"title": "Test Page"}

        result = prepare_page_payload(payload)

        # Should return unchanged payload
        assert result == payload

    def test_empty_payload(self):
        payload = {}

        result = prepare_page_payload(payload)

        # Should return unchanged empty payload
        assert result == {}


class TestParsePayloadParams:
    def test_valid_json(self):
        params = '{"title": "Test Page", "space": {"key": "TEST"}}'

        result = parse_payload_params(params)

        assert result == {"title": "Test Page", "space": {"key": "TEST"}}

    def test_empty_string(self):
        params = ""

        result = parse_payload_params(params)

        assert result == {}

    def test_none_params(self):
        params = None

        result = parse_payload_params(params)

        assert result == {}

    def test_invalid_json(self):
        params = '{"title": "Test Page", "space": {"key": "TEST"'

        with pytest.raises(ToolException, match="Confluence tool exception"):
            parse_payload_params(params)

    @patch("codemie_tools.core.project_management.confluence.utils.clean_json_string")
    def test_clean_json_string_called(self, mock_clean_json):
        mock_clean_json.return_value = '{"title": "Test"}'
        params = '{"title": "Test"}'

        parse_payload_params(params)

        mock_clean_json.assert_called_once_with(params)
