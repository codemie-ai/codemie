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

"""EPMCDME-15111 AC6: every metric of a fallback request carries budget_fallback_from."""

import contextvars
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.dependecies import litellm_context
from codemie.core.models import TokensUsage
from codemie.rest_api.models.base import ConversationStatus
from codemie.rest_api.models.settings import LiteLLMContext
from codemie.service.monitoring.base_monitoring_service import send_log_metric
from codemie.service.monitoring.conversation_monitoring_service import ConversationMonitoringService


def _emit(ctx):
    captured = {}

    def run():
        if ctx is not None:
            litellm_context.set(ctx)
        with patch("codemie.service.monitoring.base_monitoring_service.logger"):
            attributes = {"project": "alice@example.com"}
            send_log_metric("some_metric", attributes)
            captured.update(attributes)

    contextvars.copy_context().run(run)
    return captured


def test_fallback_context_adds_marker():
    ctx = LiteLLMContext(credentials=None, current_project="alice@example.com", budget_fallback_from="philips-hr")

    assert _emit(ctx)["budget_fallback_from"] == "philips-hr"


def test_no_fallback_adds_nothing():
    ctx = LiteLLMContext(credentials=None, current_project="philips-hr")

    assert "budget_fallback_from" not in _emit(ctx)


def test_no_context_adds_nothing():
    assert "budget_fallback_from" not in _emit(None)


def test_fallback_kind_is_added_with_the_marker():
    """EPMCDME-16625: analytics tell a default-project charge from a personal one."""
    ctx = LiteLLMContext(
        credentials=None,
        current_project="team-d",
        budget_fallback_from="team-a",
        budget_fallback_kind="default_project",
    )

    attributes = _emit(ctx)

    assert attributes["budget_fallback_from"] == "team-a"
    assert attributes["budget_fallback_kind"] == "default_project"


def test_no_kind_without_a_fallback():
    assert "budget_fallback_kind" not in _emit(LiteLLMContext(credentials=None, current_project="team-a"))


class TestAWebCallNamesTheSameProjectInBothStores:
    @pytest.mark.parametrize(
        "current_project, kind, expected",
        [
            pytest.param("alice@example.com", "personal", "team-a", id="personal_pays"),
            pytest.param("team-d", "default_project", "team-d", id="the_default_project_pays"),
            pytest.param("team-a", None, "team-a", id="the_named_project_pays"),
        ],
    )
    def test_the_chat_metric_and_the_spend_row(self, current_project, kind, expected):
        from codemie.enterprise.litellm.llm_factory import _spend_attribution_values

        ctx = LiteLLMContext(
            credentials=None,
            current_project=current_project,
            principal_email="alice@example.com",
            budget_fallback_from="team-a" if kind else None,
            budget_fallback_kind=kind,
            named_project="team-a",
        )
        litellm_context.set(ctx)
        with patch.object(ConversationMonitoringService, "send_count_metric") as mock_send:
            ConversationMonitoringService.send_conversation_metric(
                MagicMock(id="u-1", username="alice"),
                MagicMock(project="elsewhere"),
                TokensUsage(input_tokens=1, output_tokens=1, money_spent=0.1),
                1.0,
                "conversation",
                "gpt-4.1",
                ConversationStatus.SUCCESS,
            )
        row = _spend_attribution_values(
            request_id="req-1", user_id="u-1", category=None, litellm_context=ctx, username="alice"
        )

        assert mock_send.call_args.kwargs["attributes"]["project"] == expected
        assert row["project"] == expected
