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

"""GET /v1/codeminions/public-host-groups: the configured groups and a CodeMinion's unavailable references."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from codemie.configs import component_resolution, config
from codemie.configs.customer_config import CustomerConfig
from codemie.configs.public_hosts import (
    PUBLIC_HOST_GROUPS_COMPONENT_ID,
    PUBLIC_HOST_GROUPS_FIELD,
    PublicHostGroup,
    PublicHostGroupsReader,
)
from codemie.core.codeminion_config import CodeMinionConfig
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import AssistantType
from codemie.rest_api.routers import codeminions_public_hosts
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie.service.codeminions_chat import public_host_groups as service

PATH = "/v1/codeminions/public-host-groups"
GROUPS = [
    PublicHostGroup(id="npm", label="npm", hosts=("registry.npmjs.org",)),
    PublicHostGroup(id="pip", label="Python packages (pip)", hosts=("pypi.org", "files.pythonhosted.org")),
]
CONFIGURED = [
    {"id": "npm", "label": "npm", "hosts": ["registry.npmjs.org"], "available": True},
    {"id": "pip", "label": "Python packages (pip)", "hosts": ["pypi.org", "files.pythonhosted.org"], "available": True},
]


def _minion(**public_hosts) -> SimpleNamespace:
    return SimpleNamespace(
        id="a-1",
        type=AssistantType.CODEMINION,
        codeminion=CodeMinionConfig(public_hosts=public_hosts),
    )


@pytest.fixture
def app(monkeypatch) -> FastAPI:
    monkeypatch.setattr(config, "ENV", "dev")
    app = FastAPI()
    app.include_router(codeminions_public_hosts.router)

    async def _authenticate(request: Request) -> User:
        request.state.user = User(id="u-1", username="u1", project_names=["p1"])
        return request.state.user

    app.dependency_overrides[authenticate] = _authenticate

    @app.exception_handler(ExtendedHTTPException)
    async def _handler(_request: Request, exc: ExtendedHTTPException):
        return JSONResponse(status_code=exc.code, content={"error": {"message": exc.message}})

    return app


@pytest.fixture(autouse=True)
def groups(monkeypatch):
    monkeypatch.setattr(service, "configured_groups", lambda: list(GROUPS))


@pytest.fixture
def flag():
    with patch.object(CustomerConfig, "is_feature_enabled", return_value=True):
        yield


def _assistants(found):
    return patch.object(service.Assistant, "find_by_id", side_effect=lambda assistant_id: found)


def _can_read(allowed: bool):
    return patch.object(service.Ability, "can", return_value=allowed)


def test_lists_every_configured_group_as_available(app, flag):
    response = TestClient(app).get(PATH)
    assert response.status_code == 200
    assert response.json() == CONFIGURED


def test_no_configured_group_is_an_empty_list(app, flag, monkeypatch):
    monkeypatch.setattr(service, "configured_groups", lambda: [])
    assert TestClient(app).get(PATH).json() == []


def test_a_minions_references_the_config_no_longer_holds_are_unavailable_once(app, flag):
    minion = _minion(setup=["npm", "gone"], work=["old", "gone", "pip"])
    with _assistants(minion), _can_read(True):
        response = TestClient(app).get(PATH, params={"assistant_id": "a-1"})
    assert response.status_code == 200
    assert response.json() == [
        *CONFIGURED,
        {"id": "gone", "label": "gone", "hosts": [], "available": False},
        {"id": "old", "label": "old", "hosts": [], "available": False},
    ]


@pytest.mark.parametrize(
    ("found", "readable"),
    [
        (None, True),
        (SimpleNamespace(id="a-1", type=AssistantType.CODEMIE, codeminion=None), True),
        (_minion(setup=["gone"]), False),
    ],
    ids=["missing", "not-a-codeminion", "not-readable"],
)
def test_an_assistant_the_caller_cannot_use_here_is_404(app, flag, found, readable):
    with _assistants(found), _can_read(readable):
        response = TestClient(app).get(PATH, params={"assistant_id": "a-1"})
    assert response.status_code == 404


def test_flag_off_answers_404(app):
    with patch.object(CustomerConfig, "is_feature_enabled", return_value=False):
        assert TestClient(app).get(PATH).status_code == 404


def _reader_over_the_file(tmp_path, monkeypatch) -> None:
    path = tmp_path / "customer-config.yaml"
    path.write_text("components: []\npublic_host_groups: []\n")
    reader = PublicHostGroupsReader(path, [])
    monkeypatch.setattr(service, "configured_groups", reader.current)


def _publish_groups(text: str) -> None:
    component_resolution.publish_snapshot({PUBLIC_HOST_GROUPS_COMPONENT_ID: {PUBLIC_HOST_GROUPS_FIELD: text}})


def test_the_form_shows_groups_published_by_the_setting_and_marks_a_removed_one_unavailable(
    app, flag, tmp_path, monkeypatch
):
    _reader_over_the_file(tmp_path, monkeypatch)
    try:
        _publish_groups("npm | npm | registry.npmjs.org\ngone | Gone | gone.example")
        client = TestClient(app)
        assert [g["id"] for g in client.get(PATH).json()] == ["npm", "gone"]

        _publish_groups("npm | npm | registry.npmjs.org")
        with _assistants(_minion(setup=["gone"])), _can_read(True):
            response = client.get(PATH, params={"assistant_id": "a-1"})
        assert response.json() == [
            {"id": "npm", "label": "npm", "hosts": ["registry.npmjs.org"], "available": True},
            {"id": "gone", "label": "gone", "hosts": [], "available": False},
        ]
    finally:
        component_resolution.clear_snapshot()
