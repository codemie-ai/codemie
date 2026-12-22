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

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from codemie.configs import config
from codemie.configs.logger import logger
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.parity_cases import DETAIL_CASES
from tests.codemie_acs.seed import seed

MODES = [("legacy", "legacy")]
HTTP_CASES = [case for case in DETAIL_CASES if not case.via_login]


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
def seeded(sync_engine):
    return seed(sync_engine)


@pytest.fixture
def client():
    return TestClient(app)


def _detail(client: TestClient, assistant_id: str):
    return client.get(f"/v1/assistants/id/{assistant_id}")


@pytest.mark.parametrize(("mode", "implementation"), MODES)
@pytest.mark.parametrize("case", HTTP_CASES, ids=[case.id for case in HTTP_CASES])
def test_detail_route_returns_the_result_of_today(mode, implementation, case, seeded, client):
    with as_user(load_user(seeded.users[case.user])):
        response = _detail(client, seeded.assistant_id(case.assistant))

    assert (mode, implementation) in MODES
    assert response.status_code == case.legacy_status
    assert (response.status_code == 200) is case.verdict
    if response.status_code == 200:
        assert response.json()["id"] == seeded.assistant_id(case.assistant)
        assert response.json()["user_abilities"] == case.user_abilities


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_denied_read_returns_the_body_of_today(mode, implementation, seeded, client):
    with as_user(load_user(seeded.users["X"])):
        response = _detail(client, seeded.assistant_id("P"))

    assert (mode, implementation) in MODES
    assert response.status_code == 401
    assert response.json() == {
        "error": {
            "message": "Access denied",
            "details": "You do not have the necessary permissions to view this entity.",
            "help": "Please ensure you have the correct role or permissions assigned to your account. "
            "If you believe this is an error, contact your system administrator.",
        }
    }


@pytest.mark.parametrize(("mode", "implementation"), MODES)
def test_missing_id_returns_the_body_of_today(mode, implementation, seeded, client):
    with as_user(load_user(seeded.users["O"])):
        response = _detail(client, seeded.missing_assistant_id)

    assert (mode, implementation) in MODES
    assert response.status_code == 404
    assert response.json() == {
        "error": {
            "message": "Assistant not found",
            "details": f"No assistant found with the id '{seeded.missing_assistant_id}'.",
            "help": "Please check the assistant id and ensure it is correct. ",
        }
    }


def _failing_find(assistant_id: str):
    raise OperationalError("SELECT 1", {}, Exception("connection lost"))


def test_a_failing_read_in_legacy_keeps_the_internal_error_of_today(seeded, check_failures, monkeypatch):
    monkeypatch.setattr(Assistant, "find_by_id", _failing_find)

    assert not config.is_local
    with as_user(load_user(seeded.users["O"])):
        response = TestClient(app, raise_server_exceptions=False).get(f"/v1/assistants/id/{seeded.assistant_id('P')}")

    assert response.status_code == 500
    assert response.json()["error"]["message"] == "An internal error occurred. Please contact support."
    assert "Request ID" in response.json()["error"]["details"]
    assert check_failures() == []
