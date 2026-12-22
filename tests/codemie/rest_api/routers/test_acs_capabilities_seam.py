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

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import extended_http_exception_handler
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.api import AcsMode
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.testing import acs_seam, authenticate_as

ROUTE = "/v1/acs/capabilities"


@pytest.fixture
def client():
    app = FastAPI()
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    bootstrap.install(app)
    app.dependency_overrides[authenticate] = authenticate_as(User(id="reader-1", username="reader", name="Reader"))
    return TestClient(app)


def test_an_allowing_seam_holds_every_shipped_permission_sorted_and_echoes_the_project(client):
    with acs_seam(verdict=True):
        response = client.get(ROUTE, params={"project": "demo"})

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["permissions"] == sorted(entry.code for entry in SHIPPED_REGISTRY.permissions)
    assert body["permissions"]
    assert body["scoped_permissions"] == []
    assert body["project"] == "demo"


def test_a_refusing_seam_holds_no_permission(client):
    with acs_seam(verdict=False):
        response = client.get(ROUTE)

    assert response.status_code == status.HTTP_200_OK
    assert response.json()["permissions"] == []
    assert response.json()["scoped_permissions"] == []
    assert response.json()["project"] is None


@pytest.mark.parametrize(
    ("mode", "after_revert", "sync_started"),
    [
        (AcsMode.LEGACY, False, False),
        (AcsMode.LEGACY, True, True),
        (AcsMode.SHADOW, False, True),
        (AcsMode.ENFORCE, False, True),
    ],
)
def test_the_seam_reports_the_sync_flag_by_mode_and_revert(client, mode, after_revert, sync_started):
    with acs_seam(mode=mode, after_revert=after_revert):
        response = client.get(ROUTE)

    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["mode"] == mode.value
    assert body["after_revert"] is after_revert
    assert body["sync_started"] is sync_started
