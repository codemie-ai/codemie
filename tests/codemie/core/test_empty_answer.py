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


from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage

from codemie.configs import config
from codemie.core.empty_answer import (
    EmptyAnswerInfo,
    describe_final_message,
    is_empty_answer,
    is_empty_answer_failure,
    record_empty_answer,
)


@pytest.mark.parametrize("value", [None, "", "  \n"])
def test_is_empty_answer_true(value):
    assert is_empty_answer(value) is True


@pytest.mark.parametrize("value", ["x", {"a": 1}])
def test_is_empty_answer_false(value):
    assert is_empty_answer(value) is False


@pytest.mark.parametrize(
    "message,kind,reason",
    [
        (AIMessage(content=""), "string", "unknown"),
        (AIMessage(content=[{"type": "thinking", "thinking": "hm"}]), "thinking_only", "unknown"),
        (AIMessage(content=[{"type": "text", "text": "hi"}]), "text_blocks", "unknown"),
        (
            AIMessage(content="", tool_calls=[{"name": "t", "args": {}, "id": "1"}]),
            "tool_calls",
            "unknown",
        ),
        (AIMessage(content="", response_metadata={"finish_reason": "stop"}), "string", "stop"),
        (AIMessage(content="", response_metadata={"stop_reason": "max_tokens"}), "string", "length"),
        (AIMessage(content="", response_metadata={"stopReason": "weird_value"}), "string", "other"),
    ],
)
def test_describe_final_message(message, kind, reason):
    info = describe_final_message(message)
    assert (info.content_kind, info.finish_reason) == (kind, reason)


def test_describe_final_message_none():
    assert describe_final_message(None) == EmptyAnswerInfo("none", "unknown")


def test_record_empty_answer_emits_one_log_and_one_counter():
    info = EmptyAnswerInfo("thinking_only", "stop")
    with (
        patch("codemie.core.empty_answer.logger") as mock_logger,
        patch(
            "codemie.service.monitoring.conversation_monitoring_service.ConversationMonitoringService.send_count_metric"
        ) as mock_metric,
    ):
        record_empty_answer("gpt-x", info)

    assert mock_logger.warning.call_count == 1
    assert mock_metric.call_count == 1
    attrs = mock_metric.call_args.kwargs["attributes"]
    assert attrs["llm_model"] == "gpt-x"
    assert attrs["content_kind"] == "thinking_only"
    assert attrs["finish_reason"] == "stop"
    assert mock_metric.call_args.kwargs["name"] == "codemie_empty_answer_total"


def test_record_empty_answer_never_raises():
    with patch(
        "codemie.service.monitoring.conversation_monitoring_service.ConversationMonitoringService.send_count_metric",
        side_effect=RuntimeError("boom"),
    ):
        record_empty_answer("m", EmptyAnswerInfo())


def test_is_empty_answer_failure_matches_only_constant_with_error_status():
    assert is_empty_answer_failure("error", config.AGENT_MSG_EMPTY_ANSWER) is True
    assert is_empty_answer_failure("success", config.AGENT_MSG_EMPTY_ANSWER) is False
    assert is_empty_answer_failure("error", config.AGENT_MSG_TIMEOUT) is False
    assert is_empty_answer_failure(None, None) is False
