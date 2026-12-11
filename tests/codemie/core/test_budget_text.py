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

"""Unit tests for the shared budget text rule in codemie.core.budget_text."""

import pytest

from codemie.core.budget_text import BUDGET_LINE_MAX_CHARS, budget_context_line, budget_error_text, is_budget_line
from codemie.core.error_constants import BUDGET_MESSAGE_KEY, CURRENT_COST_KEY, MAX_BUDGET_KEY


# ---------------------------------------------------------------------------
# Budget text rule shared by the assistant and the CodeMinion projection
# ---------------------------------------------------------------------------

# The End User shape is LiteLLM's recorded sample; the project and key shapes are ASSUMED.
END_USER_LINE = "ExceededBudget: End User=user@example.com_premium_models over budget. Spend=300.16, Budget=300.0"
PROJECT_LINE = "Budget has been exceeded! Project=project-a Current cost: 120.5, Max budget: 100.0"
KEY_LINE = "Budget has been exceeded! Current cost: 12.5, Max budget: 10.0"
PREMIUM_ADVICE = (
    "Your budget for premium models (premium models) has been exceeded. "
    "To continue, please switch to regular models. "
    "If you are using codemie-cli, run 'codemie setup' and select a different model, "
    "or pass the --model flag (e.g. codemie --model <regular-model>). "
    "For more information refer to https://docs.codemie.ai/user-guide/codemie-cli/"
)


class TestBudgetText:
    def test_budget_context_line_and_text_follow_the_assistant_rule(self):
        pair = {CURRENT_COST_KEY: 12.5, MAX_BUDGET_KEY: 10.0, BUDGET_MESSAGE_KEY: KEY_LINE}
        assert budget_context_line(pair) == (
            "Budget has been exceeded: Your current spending: 12.5, available budget: 10.0"
        )
        assert budget_context_line({BUDGET_MESSAGE_KEY: END_USER_LINE}) == END_USER_LINE
        assert budget_context_line({}) is None
        assert budget_context_line({BUDGET_MESSAGE_KEY: ""}) is None

        assert budget_error_text("First.", {BUDGET_MESSAGE_KEY: KEY_LINE}) == f"First.\n{KEY_LINE}"
        assert budget_error_text("First.", {}) is None

    @pytest.mark.parametrize("line", [END_USER_LINE, PROJECT_LINE, KEY_LINE])
    def test_is_budget_line_accepts_litellm_shapes(self, line):
        assert is_budget_line(line)

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(None, id="none"),
            pytest.param(42, id="int"),
            pytest.param({"line": KEY_LINE}, id="dict"),
            pytest.param(
                "ExceededBudget: End User=" + "u" * BUDGET_LINE_MAX_CHARS + " over budget. Spend=1, Budget=1",
                id="too-long",
            ),
            pytest.param("Budget exceeded, top up at https://example.com/top-up", id="free-text"),
            pytest.param(PREMIUM_ADVICE, id="premium-advice"),
            pytest.param(PREMIUM_ADVICE[: BUDGET_LINE_MAX_CHARS - 1], id="premium-advice-short"),
            pytest.param(KEY_LINE + " Contact admin@example.com", id="trailing-text"),
            pytest.param("Note: " + KEY_LINE, id="leading-text"),
        ],
    )
    def test_is_budget_line_rejects_everything_else(self, value):
        assert not is_budget_line(value)
