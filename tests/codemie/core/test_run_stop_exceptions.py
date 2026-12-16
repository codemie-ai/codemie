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

"""The run-stop exceptions: retry flag, the shared tuple and the cause reader."""

import json

import pytest

from codemie.core.exceptions import (
    RUN_STOP_EXCEPTIONS,
    USER_TOKEN_REQUIRED_CAUSE,
    GitLabAuthRequiredException,
    JiraAuthRequiredException,
    MCPAuthenticationRequiredException,
    UserTokenRequiredException,
    parse_stop_cause,
)
from codemie.core.workflow_models.workflow_models import WorkflowRetryPolicy


def test_both_stops_are_not_retryable():
    assert UserTokenRequiredException.RETRYABLE is False
    assert MCPAuthenticationRequiredException.RETRYABLE is False


def test_mcp_subclasses_inherit_the_retry_flag():
    assert GitLabAuthRequiredException("s").RETRYABLE is False
    assert JiraAuthRequiredException("s").RETRYABLE is False


def test_token_stop_is_not_a_subclass_of_the_mcp_stop():
    assert not issubclass(UserTokenRequiredException, MCPAuthenticationRequiredException)


def test_tuple_holds_both_stops():
    assert set(RUN_STOP_EXCEPTIONS) == {MCPAuthenticationRequiredException, UserTokenRequiredException}


@pytest.mark.parametrize("exc", [MCPAuthenticationRequiredException({}), UserTokenRequiredException({})])
def test_retry_policy_does_not_retry_a_stop(exc):
    assert WorkflowRetryPolicy.custom_retry_on(exc) is False


def test_parse_stop_cause_reads_the_cause():
    assert parse_stop_cause(json.dumps({"cause": USER_TOKEN_REQUIRED_CAUSE})) == "user_token_required"


@pytest.mark.parametrize(
    "output", [json.dumps({"error": "authentication_required"}), "not json", None, "", "[1]", '{"cause": 5}']
)
def test_parse_stop_cause_returns_none(output):
    assert parse_stop_cause(output) is None
