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

"""Who pays for a proxied call of a cohort-limited caller whose model every source allows (EPMCDME-19241, AC25)."""

from __future__ import annotations

import importlib
import json
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import httpx
import pytest
from fastapi import BackgroundTasks
from starlette.datastructures import Headers

from codemie.configs import config
from codemie.configs.llm_config import LLMModel, ModelStatus
from codemie.core.constants import LLM_MODEL, PROJECT, SPEND_ATTRIBUTION_PROJECT
from codemie.enterprise.litellm.budget_categories import BudgetCategory
from codemie.enterprise.litellm.credentials import ResolvedLiteLLMUserCredentials
from codemie.rest_api.models.settings import LiteLLMCredentials
from codemie.rest_api.security.user import User
from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.service.llm_service.llm_service import LLMService, llm_service
from codemie.service.monitoring.metrics_constants import MetricsAttributes
from codemie.service.user.user_by_id_loader import UserLookup

PR = "codemie.enterprise.litellm.proxy_router"
LLM = "codemie.service.llm"
# The package re-exports its APIRouter under the module's name, so the module is imported by path.
proxy_router = importlib.import_module(PR)

MODEL = "gpt-4.1"
USER_ID = "7b0f2c1e-3d5a-4f6b-8c9d-0e1f2a3b4c5d"

CHAT = pytest.param("/v1/chat/completions", "gpt-4.1", id="chat")
MODELS_LIST = pytest.param("/v1/models", "unknown", id="models_list")

HEADER_PROJECT_PAYS = {
    "project": "team-a",
    "spend_project": "team-a",
    "category": "cli",
    "scope": "project",
    "fallback_from": None,
    "fallback_kind": None,
    "funding_unknown": None,
    "authorization": "Bearer key-of-team-a",
    "customer": "member-of-team-a",
    "codemie_project": "team-a",
}
DEFAULT_PROJECT_PAYS = {
    "project": "team-d",
    "spend_project": "team-d",
    "category": "cli",
    "scope": "project",
    "fallback_from": "team-a",
    "fallback_kind": "default_project",
    "funding_unknown": None,
    "authorization": "Bearer key-of-team-d",
    "customer": "member-of-team-d",
    "codemie_project": "team-d",
}
PERSONAL_BUDGET_PAYS = {
    "project": "alice@example.com",
    "spend_project": "team-a",
    "category": "cli",
    "scope": "user",
    "fallback_from": "team-a",
    "fallback_kind": "personal",
    "funding_unknown": None,
    "authorization": "Bearer app-key",
    "customer": "alice_codemie_cli",
    "codemie_project": "team-a",
}
PERSONAL_KEY_PAYS = {
    "project": "team-a",
    "spend_project": "team-a",
    "category": "cli",
    "scope": "user",
    "fallback_from": None,
    "fallback_kind": None,
    "funding_unknown": None,
    "authorization": "Bearer own-key",
    "customer": None,
    "codemie_project": "team-a",
}


class _Funding:
    """Budget storage: which projects are funded, whose check fails once, and where the user keeps an own key."""

    def __init__(self, funded=(), unreadable_once=(), own_key_project=None):
        self.funded = set(funded)
        self.unreadable = set(unreadable_once)
        self.own_key_project = own_key_project

    async def scopes(self, project, _user_id):
        if project in self.unreadable:
            self.unreadable.remove(project)
            raise RuntimeError("db blip")
        return {BudgetCategory.CLI} if project in self.funded else set()

    async def resolve(self, _session, *, project_name, **_kwargs):
        return MagicMock(project_name=project_name)

    async def dispatch_runtime(self, resolved, **_kwargs):
        project = resolved.project_name
        if project not in self.funded:
            return None
        return SimpleNamespace(
            provider="litellm",
            headers={"x-litellm-customer-id": f"member-of-{project}"},
            api_key=f"key-of-{project}",
            base_url=None,
        )

    def own_key(self, *, project_name, **_kwargs):
        if self.own_key_project is None or project_name != self.own_key_project:
            return None
        credentials = LiteLLMCredentials(api_key="own-key", url="https://litellm.test")
        return ResolvedLiteLLMUserCredentials(credentials=credentials, setting_id="s-1", alias="mine")


@asynccontextmanager
async def _no_async_session():
    yield MagicMock()


@pytest.fixture
def user() -> User:
    with patch.object(config, "ENV", "dev"):
        return User(
            id=USER_ID,
            username="alice",
            email="alice@example.com",
            project_names=["team-a", "team-d", "alice@example.com"],
            default_project="team-d",
        )


@pytest.fixture
def cohort():
    """The caller's cohort limit; a test sets `limit` to None for a caller without one."""
    return SimpleNamespace(limit=CohortLimit(frozenset({MODEL}), (MODEL,)))


@pytest.fixture(autouse=True)
def model_access(user, cohort):
    """Cohort and project lists that all allow the model."""
    catalog = [LLMModel(base_name=MODEL, deployment_name=MODEL, enabled=True, status=ModelStatus.ENABLED)]
    enabled = MagicMock()
    enabled.is_feature_enabled.return_value = True

    def project(name):
        return SimpleNamespace(name=name, id=name, allowed_models=[MODEL], default_model=MODEL)

    with ExitStack() as stack:
        for context in (
            patch(f"{LLM}.model_access.customer_config", enabled),
            patch(f"{LLM}.model_availability_service.customer_config", enabled),
            patch(f"{LLM}.model_access_context.customer_config", enabled),
            patch(f"{LLM}.model_access_context.cohort_list_for_user", side_effect=lambda _user_id: cohort.limit),
            patch(f"{LLM}.model_access.load_user_override", return_value=None),
            patch(f"{LLM}.model_availability_service.load_user_override", return_value=None),
            patch("codemie.core.models.Application.get_by_id", side_effect=project),
            patch("codemie.service.user.user_by_id_loader.load_user_by_id", return_value=UserLookup(user, True)),
            patch("codemie.clients.postgres.get_session", return_value=MagicMock()),
            patch.object(llm_service, "get_all_llm_model_info", return_value=catalog),
            patch.object(llm_service, "get_all_embedding_model_info", return_value=[]),
            patch.object(llm_service, "get_llm_routers", return_value=[]),
            patch.object(llm_service, "get_all_routers", return_value=[]),
            patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value=MODEL),
        ):
            stack.enter_context(context)
        yield


def _request(endpoint: str) -> MagicMock:
    listing = endpoint == "/v1/models"
    request = MagicMock()
    request.method = "GET" if listing else "POST"
    request.headers = Headers(
        {
            "X-CodeMie-Client": "codemie-cli",
            "X-CodeMie-Request-ID": "req-1",
            "X-CodeMie-Project": "team-a",
        }
    )
    request.body = AsyncMock(return_value=b"" if listing else json.dumps({"model": MODEL, "messages": []}).encode())
    return request


async def _proxied(endpoint: str, user: User, funding: _Funding) -> tuple[dict, dict]:
    """Proxy one call naming team-a; return the request_info metrics received and the headers sent to LiteLLM."""
    client = MagicMock()
    client.send = AsyncMock(return_value=httpx.Response(200, json={"data": [{"id": MODEL, "object": "model"}]}))
    background_tasks = BackgroundTasks()
    applications = "codemie.repository.application_repository.application_repository"
    memberships = "codemie.repository.user_project_repository.user_project_repository"
    with ExitStack() as stack:
        for context in (
            patch(f"{PR}.is_litellm_enabled", return_value=True),
            patch(f"{PR}.config.LITE_LLM_PROXY_APP_KEY", "app-key"),
            patch(f"{PR}.config.LLM_PROXY_TRACK_USAGE", False),
            patch(f"{PR}.get_async_session", new=_no_async_session),
            patch(
                f"{applications}.aget_active_by_name_case_insensitive",
                new=AsyncMock(return_value=SimpleNamespace(name="team-a")),
            ),
            patch(f"{memberships}.aget_by_user_and_project", new=AsyncMock(return_value=MagicMock())),
            patch(f"{PR}.resolve_litellm_user_credentials", side_effect=funding.own_key),
            patch(f"{PR}.get_premium_username", return_value=None),
            patch(f"{PR}._probe_project_budget_scopes", new=funding.scopes),
            patch(f"{PR}.ensure_project_member_runtime_ready", new=AsyncMock()),
            patch(f"{PR}.budget_resolution_service", funding),
            patch(
                f"{PR}.budget_service.get_all_category_budget_ids_for_request",
                new=AsyncMock(return_value={"cli": "cli-budget"}),
            ),
            patch(f"{PR}.budget_service.track_proxy_budget_assignment_for_request", new=AsyncMock()),
            patch(f"{PR}.guard_personal_charge", new=AsyncMock()),
            patch(f"{PR}.check_user_budget", return_value=None),
            patch(f"{PR}.get_llm_proxy_client", return_value=client),
        ):
            stack.enter_context(context)
        track = stack.enter_context(patch(f"{PR}.LLMProxyMonitoringService.track_proxy_metrics"))
        await proxy_router._proxy_to_llm_proxy(
            request=_request(endpoint), user=user, endpoint=endpoint, background_tasks=background_tasks
        )
        await background_tasks()
    return track.call_args.kwargs["request_info"], client.build_request.call_args.kwargs["headers"]


def _charge(info: dict, headers: dict) -> dict:
    """Everything that says who pays: the metrics fields and the attribution headers."""
    metadata = json.loads(headers["x-litellm-spend-logs-metadata"])
    return {
        "project": info[PROJECT],
        "spend_project": info[SPEND_ATTRIBUTION_PROJECT],
        "category": info[proxy_router.SPEND_ATTRIBUTION_CATEGORY],
        "scope": info[proxy_router.SPEND_SCOPE],
        "fallback_from": info.get(MetricsAttributes.BUDGET_FALLBACK_FROM),
        "fallback_kind": info.get(MetricsAttributes.BUDGET_FALLBACK_KIND),
        "funding_unknown": info.get(MetricsAttributes.BUDGET_FUNDING_UNKNOWN),
        "authorization": headers["Authorization"],
        "customer": headers.get("x-litellm-customer-id"),
        "codemie_project": metadata.get("codemie_project"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, model", [CHAT, MODELS_LIST])
@pytest.mark.parametrize(
    "funding, expected",
    [
        pytest.param({"funded": ["team-a", "team-d"]}, HEADER_PROJECT_PAYS, id="header_project_funded"),
        pytest.param({"funded": ["team-d"]}, DEFAULT_PROJECT_PAYS, id="only_default_project_funded"),
        pytest.param({}, PERSONAL_BUDGET_PAYS, id="nothing_funded"),
        pytest.param(
            {"funded": ["team-a", "team-d"], "own_key_project": "team-a"}, PERSONAL_KEY_PAYS, id="personal_key"
        ),
        pytest.param(
            {"funded": ["team-d"], "unreadable_once": ["team-a"]},
            {**DEFAULT_PROJECT_PAYS, "funding_unknown": True},
            id="header_project_funding_unreadable",
        ),
    ],
)
async def test_a_limited_caller_is_charged_by_funding_alone(endpoint, model, funding, expected, user):
    info, headers = await _proxied(endpoint, user, _Funding(**funding))

    assert info[LLM_MODEL] == model
    assert _charge(info, headers) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint, model", [CHAT, MODELS_LIST])
async def test_a_caller_without_a_cohort_limit_is_charged_the_same(endpoint, model, user, cohort):
    cohort.limit = None

    info, headers = await _proxied(endpoint, user, _Funding(funded=["team-a", "team-d"]))

    assert info[LLM_MODEL] == model
    assert _charge(info, headers) == HEADER_PROJECT_PAYS


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["/v1/chat/completions", "/v1/models"])
async def test_litellm_gets_no_other_header_and_the_row_names_the_caller(endpoint, user):
    _, headers = await _proxied(endpoint, user, _Funding(funded=["team-a"]))

    metadata = json.loads(headers.pop("x-litellm-spend-logs-metadata"))
    assert metadata.pop("codemie_run_id")
    assert metadata == {
        "codemie_request_id": "req-1",
        "codemie_user_id": "7b0f2c1e-3d5a-4f6b-8c9d-0e1f2a3b4c5d",
        "codemie_category": "cli",
        "codemie_project": "team-a",
        "codemie_origin": "cli",
        "codemie_client": "codemie-cli",
    }
    assert headers == {"Authorization": "Bearer key-of-team-a", "x-litellm-customer-id": "member-of-team-a"}
