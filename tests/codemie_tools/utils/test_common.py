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

from unittest.mock import MagicMock

from pydantic import BaseModel, ValidationError

from codemie_tools.base.utils import HEALTHCHECK_ERROR_MAX_CHARS, healthcheck_error_message, humanize_error


class TestModel(BaseModel):
    name: str
    age: int
    gender: str


def test_regular_error():
    try:
        raise ValueError("This is a regular error")
    except Exception as e:
        assert humanize_error(e) == "This is a regular error"


def test_pydantic_validation_error():
    try:
        TestModel(name="John", age="twenty")
    except ValidationError as e:
        expected = "Age: input should be a valid integer, unable to parse string as an integer, gender: field required"
        assert humanize_error(e) == expected


def test_pydantic_validation_error_ex():
    e = MagicMock(spec=ValidationError)
    e.__str__.return_value = "Invalid value: 'value'"
    e.errors.return_value = None
    assert humanize_error(e) == "Invalid value: 'value'"


def test_healthcheck_error_message_redacts_connection_string_credentials():
    error = ConnectionError("could not connect to postgresql://admin:s3cret@db.internal:5432/app")

    message = healthcheck_error_message(error)

    assert message == "could not connect to postgresql://***:***@db.internal:5432/app"
    assert "s3cret" not in message


def test_healthcheck_error_message_redacts_secret_keys_in_json_body():
    error = ValueError('Response: {"api_key": "abc123", "client_secret": "xyz", "name": "ok"}')

    message = healthcheck_error_message(error)

    assert message == 'Response: {"api_key": "***", "client_secret": "***", "name": "ok"}'


def test_healthcheck_error_message_flattens_and_bounds_long_text():
    error = ValueError("line one\nline two " + "x" * 1000)

    message = healthcheck_error_message(error)

    assert "\n" not in message
    assert message.endswith("...")
    assert len(message) <= HEALTHCHECK_ERROR_MAX_CHARS + len("...")


def test_healthcheck_error_message_keeps_short_plain_text_unchanged():
    assert healthcheck_error_message(AssertionError("Access denied")) == "Access denied"


def test_healthcheck_error_message_keeps_postgres_auth_failed_phrase():
    error = ValueError('FATAL: password authentication failed for user "admin" password=hunter2')

    message = healthcheck_error_message(error)

    assert "password authentication failed" in message
    assert "hunter2" not in message
    assert "admin" not in message


def test_healthcheck_error_message_humanizes_validation_error():
    try:
        TestModel(name="John", age="twenty")
    except ValidationError as e:
        assert healthcheck_error_message(e) == humanize_error(e)
