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

"""user_input on the workflow execution request models: real lone surrogates are replaced, escaped text is untouched."""

import pytest

from codemie.core.workflow_models.workflow_execution import (
    CreateWorkflowExecutionRequest,
    ResumeWorkflowExecutionRequest,
)

BOOK = chr(0x1F4DA)
REPL = chr(0xFFFD)
HIGH = chr(0xD83D)
LOW = chr(0xDCDA)
# The ticket payload as it reaches the model after the HTTP body is decoded: backslash-u TEXT, no surrogate chars.
BACKSLASH = chr(92)
ESCAPED_PAYLOAD = '{"pr_description": "' + BACKSLASH + 'uD83D' + BACKSLASH + 'uDCDA' + '"}'

REQUESTS = [CreateWorkflowExecutionRequest, ResumeWorkflowExecutionRequest]


@pytest.mark.parametrize("request_cls", REQUESTS)
def test_lone_surrogate_in_user_input_is_replaced(request_cls):
    request = request_cls(user_input="x " + HIGH + " y")

    request.user_input.encode("utf-8")
    assert request.user_input == "x " + REPL + " y"


@pytest.mark.parametrize("request_cls", REQUESTS)
def test_adjacent_surrogate_chars_are_repaired_to_the_emoji(request_cls):
    request = request_cls(user_input="a" + HIGH + LOW + "b")

    request.user_input.encode("utf-8")
    assert request.user_input == "a" + BOOK + "b"


@pytest.mark.parametrize("request_cls", REQUESTS)
def test_escaped_ticket_payload_reaches_the_parser_unchanged(request_cls):
    """Control: no surrogate char exists yet, so the validator must leave the backslash text alone."""
    request = request_cls(user_input=ESCAPED_PAYLOAD)

    assert request.user_input == ESCAPED_PAYLOAD
    assert BACKSLASH + 'uD83D' + BACKSLASH + 'uDCDA' in request.user_input
    assert BOOK not in request.user_input


@pytest.mark.parametrize("request_cls", REQUESTS)
def test_real_emoji_is_unchanged(request_cls):
    """Control: valid text passes before and after."""
    assert request_cls(user_input="hi " + BOOK).user_input == "hi " + BOOK


def test_defaults_are_kept():
    assert CreateWorkflowExecutionRequest().user_input == ""
    assert ResumeWorkflowExecutionRequest().user_input is None
    assert ResumeWorkflowExecutionRequest(user_input=None).user_input is None
