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

import logging
import warnings
from contextlib import ExitStack
from unittest.mock import patch

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient

from codemie.clients.postgres import PostgresClient
from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import extended_http_exception_handler
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.routers.assistant import catalog
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.api import AcsMode
from codemie_acs.testing import acs_seam, authenticate_as

CATALOG = "codemie.rest_api.routers.assistant.catalog"
ASSISTANT_ID = "assistant-123"
ACTIVATED = [AcsMode.ACTIVATING, AcsMode.ENFORCE]
PASSIVE_MODES = [AcsMode.LEGACY, AcsMode.SHADOW]
REFUSING_SEAMS = [{"verdict": False}, {"verbs": {"use"}}]
REFUSING_SEAM_IDS = ["no-verb", "use-only"]
ROUTE = "/v1/assistants/id/{assistant_id}"
CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
DENIAL_HELP = (
    "Please ensure you have the correct role or permissions assigned to your account. "
    "If you believe this is an error, contact your system administrator."
)
HOST_DENIAL = {
    "error": {
        "message": "Access denied",
        "details": "You do not have the necessary permissions to view this entity.",
        "help": DENIAL_HELP,
    }
}


def _assistant() -> Assistant:
    return Assistant(
        id=ASSISTANT_ID,
        name="Test Assistant",
        description="Test Description",
        project="demo",
        system_prompt="Test Prompt",
        slug="test-assistant",
    )


@pytest.fixture
def enrichment():
    with ExitStack() as stack:
        for collaborator in (
            patch(f"{CATALOG}._validate_remote_entities_and_raise"),
            patch(f"{CATALOG}.ToolsInfoService.get_tools_info", return_value=[]),
            patch(f"{CATALOG}.Assistant.get_by_ids", return_value=[]),
            patch(f"{CATALOG}._get_categories_data"),
            patch(f"{CATALOG}.AssistantRepository"),
            patch(f"{CATALOG}.GuardrailService.get_entity_guardrail_assignments", return_value=[]),
            patch(f"{CATALOG}._resolve_effective_llm_model", return_value=(None, "unavailable")),
        ):
            stack.enter_context(collaborator)
        yield


@pytest.fixture
def client(enrichment):
    app = FastAPI()
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    bootstrap.install(app)
    app.include_router(catalog.router, prefix="/v1")
    app.dependency_overrides[authenticate] = authenticate_as(User(id="reader-1", username="reader", name="Reader"))
    return TestClient(app)


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


@pytest.fixture
def check_failures():
    handler = _Capture()
    logger.handlers.insert(0, handler)
    try:
        yield lambda: [message for message in handler.messages if message.startswith("acs_check_failed:")]
    finally:
        logger.removeHandler(handler)


@pytest.fixture
def stored():
    with patch.object(Assistant, "find_by_id", return_value=_assistant()) as find_by_id:
        yield find_by_id


def _detail(client: TestClient, assistant_id: str = ASSISTANT_ID):
    return client.get(f"/v1/assistants/id/{assistant_id}")


def test_allowed_read_returns_the_assistant_with_every_ability_and_reads_no_mode(client, stored):
    PostgresClient.get_engine.reset_mock()

    response = _detail(client)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["id"] == ASSISTANT_ID
    assert response.json()["user_abilities"] == ["read", "write", "delete"]
    PostgresClient.get_engine.assert_not_called()


def test_allowed_read_serializes_the_abilities_without_a_warning(client, stored):
    with warnings.catch_warnings():
        warnings.filterwarnings("error", message="Pydantic serializer warnings")
        response = _detail(client)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["user_abilities"] == ["read", "write", "delete"]


def test_unknown_id_returns_404(client):
    with patch.object(Assistant, "find_by_id", return_value=None):
        response = _detail(client, "missing-id")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["error"]["message"] == "Assistant not found"


@pytest.mark.parametrize("mode", PASSIVE_MODES)
@pytest.mark.parametrize("seam", REFUSING_SEAMS, ids=REFUSING_SEAM_IDS)
def test_legacy_and_shadow_keep_the_401(client, stored, mode, seam):
    with acs_seam(mode=mode, **seam):
        response = _detail(client)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED
    assert response.json() == HOST_DENIAL


@pytest.mark.parametrize("mode", ACTIVATED)
def test_a_failing_object_load_in_an_activated_mode_gives_the_acs_500(client, check_failures, mode):
    with (
        acs_seam(mode=mode),
        patch.object(Assistant, "find_by_id", side_effect=RuntimeError("secret text")),
    ):
        response = _detail(client)

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert response.json() == CHECK_FAILED
    assert "secret text" not in response.text
    assert len(check_failures()) == 1
    assert "cause=object check failed" in check_failures()[0]
    assert ROUTE in check_failures()[0]
    assert ASSISTANT_ID not in check_failures()[0]


def test_enforce_with_no_verbs_hides_the_assistant_with_the_site_not_found(client, stored):
    with acs_seam(verdict=False, mode=AcsMode.ENFORCE):
        response = _detail(client)

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json()["error"]["message"] == "Assistant not found"
    assert response.json()["error"]["details"] is None or "acs_code" not in response.json()["error"]["details"]


def test_enforce_with_only_the_use_verb_refuses_the_read_with_the_acs_403(client, stored):
    with acs_seam(verbs={"use"}, mode=AcsMode.ENFORCE):
        response = _detail(client)

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["details"] == {"acs_code": "access_denied"}


def test_enforce_with_every_verb_returns_the_assistant(client, stored):
    with acs_seam(mode=AcsMode.ENFORCE):
        response = _detail(client)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["id"] == ASSISTANT_ID
