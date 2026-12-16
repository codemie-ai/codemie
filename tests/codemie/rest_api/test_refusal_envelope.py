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

"""The typed refusal kind is part of the error envelope the companion UI reads (AC18): ``error.refusal`` sits next to
``message``, so a client reads it without parsing ``details``."""

import asyncio
import json

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import extended_http_exception_handler


def _envelope(exc: ExtendedHTTPException) -> tuple[int, dict]:
    response = asyncio.run(extended_http_exception_handler(None, exc))
    return response.status_code, json.loads(response.body)["error"]


def test_a_refusal_kind_in_details_is_lifted_next_to_the_message():
    status, error = _envelope(
        ExtendedHTTPException(
            code=422,
            message="restart",
            details={"reason": "unsupported", "refusal": "old_runtime"},
        )
    )

    assert status == 422
    assert error["refusal"] == "old_runtime"
    assert error["message"] == "restart"
    assert error["details"] == {"reason": "unsupported", "refusal": "old_runtime"}


def test_an_error_without_a_refusal_kind_has_no_refusal_field():
    _, error = _envelope(ExtendedHTTPException(code=400, message="bad", details="text details"))

    assert "refusal" not in error
