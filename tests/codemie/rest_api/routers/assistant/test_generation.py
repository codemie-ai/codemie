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

from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException, ServiceAccountPersonalChargeRejected
from codemie.rest_api.models.assistant_generator import AssistantGeneratorRequest, PromptGeneratorRequest
from codemie.rest_api.routers.assistant.generation import generate_assistant, generate_assistant_prompt
from codemie.rest_api.security.user import User
from codemie.service.llm_service.llm_service import llm_service

REJECTION = "Request blocked: default project 'demo' has no platform-models budget."

LLM_FAILURES = [
    pytest.param(ServiceAccountPersonalChargeRejected(REJECTION), (403, REJECTION), id="budget_guard_rejection"),
    pytest.param(RuntimeError("model down"), (500, "Failed to generate assistant details"), id="unrelated_failure"),
]


class TestGenerationRoutesKeepTheBudgetGuardsError:
    @pytest.fixture(autouse=True)
    def boundaries(self):
        with (
            patch.object(type(llm_service), "default_llm_model", new_callable=PropertyMock, return_value="gpt-4.1"),
            patch("codemie.service.llm_service.utils.set_llm_context"),
            patch("codemie.service.assistant_generator_service.get_llm_by_credentials") as build_llm,
        ):
            self.build_llm = build_llm
            yield

    @staticmethod
    def _raw_request():
        return SimpleNamespace(state=SimpleNamespace(uuid="req-1"))

    @staticmethod
    def _user() -> User:
        return User(id="sa-1", username="svc", current_project="demo")

    @pytest.mark.parametrize(("llm_error", "expected"), LLM_FAILURES)
    def test_assistant_generation_keeps_a_budget_rejection_and_wraps_other_failures(self, llm_error, expected):
        self.build_llm.side_effect = llm_error
        request = AssistantGeneratorRequest(text="An assistant that says OK", include_tools=False, llm_model=None)

        with pytest.raises(ExtendedHTTPException) as raised:
            generate_assistant(raw_request=self._raw_request(), request=request, user=self._user())

        assert (raised.value.code, raised.value.message) == expected

    @pytest.mark.parametrize(("llm_error", "expected"), LLM_FAILURES)
    def test_prompt_generation_keeps_a_budget_rejection_and_wraps_other_failures(self, llm_error, expected):
        self.build_llm.side_effect = llm_error
        request = PromptGeneratorRequest(text="Say OK", llm_model=None)

        with pytest.raises(ExtendedHTTPException) as raised:
            generate_assistant_prompt(raw_request=self._raw_request(), request=request, user=self._user())

        assert (raised.value.code, raised.value.message) == expected
