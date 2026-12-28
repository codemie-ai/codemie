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

"""Which project's models a session's gateway call is held to, and that the choice never moves the bill."""

from __future__ import annotations

import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from codemie.configs import config
from codemie.configs.llm_config import LLMModel, ModelStatus
from codemie.core.constants import PROJECT
from codemie.rest_api.security.user import User
from codemie.service.assistant_service import AssistantService
from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.service.llm.model_access_context import model_access_scope
from codemie.service.llm_service.llm_service import LLMService, llm_service
from tests.codemie.rest_api.routers.test_integration_gateway_llm_budget import (
    DEFAULT_PROJECT,
    INBOUND_HEADERS,
    SESSION_PROJECT,
    URL,
    Env,
    FakeSessionCaller,
    _client,
    env,  # noqa: F401  # pytest fixture
)

LLM = "codemie.service.llm"


@pytest.fixture
def cohort() -> SimpleNamespace:
    return SimpleNamespace(limit=CohortLimit(frozenset({"haiku", "opus"}), ()))


@pytest.fixture
def project_models() -> dict[str, list[str]]:
    return {DEFAULT_PROJECT: ["sonnet"]}


@pytest.fixture(autouse=True)
def model_access(monkeypatch, cohort, project_models):
    monkeypatch.setattr(config, "ENV", "dev")
    catalog = [
        LLMModel(base_name=name, deployment_name=name, enabled=True, status=ModelStatus.ENABLED)
        for name in ("haiku", "sonnet", "opus")
    ]
    enabled = MagicMock()
    enabled.is_feature_enabled.return_value = True

    def project(name):
        allowed = project_models.get(name)
        return SimpleNamespace(name=name, id=name, allowed_models=allowed, default_model=allowed and allowed[0])

    with ExitStack() as stack:
        for context in (
            patch(f"{LLM}.model_access.customer_config", enabled),
            patch(f"{LLM}.model_availability_service.customer_config", enabled),
            patch(f"{LLM}.model_access_context.customer_config", enabled),
            patch(f"{LLM}.model_access_context.cohort_list_for_user", side_effect=lambda _user_id: cohort.limit),
            patch(f"{LLM}.model_access.load_user_override", return_value=None),
            patch(f"{LLM}.model_availability_service.load_user_override", return_value=None),
            patch("codemie.core.models.Application.get_by_id", side_effect=project),
            patch.object(llm_service, "get_all_llm_model_info", return_value=catalog),
            patch.object(llm_service, "get_llm_routers", return_value=[]),
            patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="haiku"),
        ):
            stack.enter_context(context)
        yield


def _owner(*projects: str, is_admin: bool = False) -> User:
    return User(
        id="owner-1",
        username="owner",
        email="owner@example.com",
        project_names=list(projects),
        default_project=DEFAULT_PROJECT,
        is_admin=is_admin,
    )


def _forwarded_model(env: Env, model: str) -> str:  # noqa: F811
    response = _client().post(URL, headers=INBOUND_HEADERS, json={"model": model, "messages": []})
    assert response.status_code == 200
    [body] = env.bodies
    return json.loads(body)["model"]


def _chat_accepts(owner: User, model: str) -> bool:
    minion = SimpleNamespace(project=SESSION_PROJECT, is_global=False, llm_model_type="haiku")
    with model_access_scope(owner):
        return AssistantService.resolve_requested_model(minion, model, owner) == model


def test_the_cohort_decides_for_an_owner_without_access_to_the_session_project(env):  # noqa: F811
    env.owner = _owner(DEFAULT_PROJECT)

    assert _chat_accepts(env.owner, "opus")
    assert _forwarded_model(env, "opus") == "opus"


@pytest.mark.parametrize(
    "projects, is_admin",
    [
        pytest.param([DEFAULT_PROJECT, SESSION_PROJECT], False, id="member"),
        pytest.param([DEFAULT_PROJECT], True, id="platform_admin_not_a_member"),
    ],
)
@pytest.mark.parametrize("model, forwarded", [("opus", "opus"), ("haiku", "opus")])
def test_the_session_projects_list_decides_for_an_owner_with_access(
    env,  # noqa: F811
    project_models,
    projects,
    is_admin,
    model,
    forwarded,
):
    project_models[SESSION_PROJECT] = ["opus"]
    env.owner = _owner(*projects, is_admin=is_admin)

    assert _chat_accepts(env.owner, model) is (model == forwarded)
    assert _forwarded_model(env, model) == forwarded


def test_without_a_session_project_the_default_projects_list_decides(env):  # noqa: F811
    env.caller = FakeSessionCaller(project=None)
    env.owner = _owner(DEFAULT_PROJECT)

    assert _forwarded_model(env, "opus") == "sonnet"


def test_an_owner_without_a_cohort_limit_keeps_the_picked_model(env, cohort):  # noqa: F811
    cohort.limit = None
    env.owner = _owner(DEFAULT_PROJECT)

    assert _forwarded_model(env, "opus") == "opus"


def test_the_session_project_of_an_owner_outside_it_never_reaches_attribution(env):  # noqa: F811
    env.owner = _owner(DEFAULT_PROJECT)

    _forwarded_model(env, "haiku")

    [seen] = env.attributed
    assert [i["cli_project"] for i in env.inputs] == [None]
    assert seen["info"][PROJECT] == DEFAULT_PROJECT
    assert seen["decision"].charged_project == DEFAULT_PROJECT
    assert SESSION_PROJECT not in str(env.credential_lookups) + str(env.sent) + str(seen["info"])
