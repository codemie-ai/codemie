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

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from codemie.rest_api.main import app
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.seed import ALPHA, Seeded, seed

PAIRS = [("O", "P"), ("G", "P"), ("M", "S")]
HOST_DENIAL = {
    "error": {
        "message": "Access denied",
        "details": "You do not have the necessary permissions to view this entity.",
        "help": "Please ensure you have the correct role or permissions assigned to your account. "
        "If you believe this is an error, contact your system administrator.",
    }
}


@pytest.fixture
def seeded(sync_engine) -> Seeded:
    result = seed(sync_engine)
    with sync_engine.begin() as connection:
        for key, item in result.assistants.items():
            connection.execute(
                text("UPDATE assistants SET slug = :slug WHERE id = :id"),
                {"slug": _slug(key), "id": item.id},
            )
    return result


@pytest.fixture
def client():
    return TestClient(app)


def _slug(assistant_key: str) -> str:
    return f"acs-{assistant_key.lower()}"


@pytest.mark.parametrize(("user", "assistant"), PAIRS, ids=[f"{user}-on-{key}" for user, key in PAIRS])
def test_slug_route_returns_the_payload_of_the_detail_route(user, assistant, seeded, client):
    with as_user(load_user(seeded.users[user])):
        by_id = client.get(f"/v1/assistants/id/{seeded.assistant_id(assistant)}")
        by_slug = client.get(f"/v1/assistants/slug/{_slug(assistant)}", params={"project": ALPHA})

    assert by_id.status_code == 200, by_id.text
    assert by_slug.status_code == 200, by_slug.text
    assert by_slug.json() == by_id.json()


@pytest.mark.parametrize("mode", ["legacy", "shadow", "activating", "enforce"])
def test_slug_route_refuses_a_user_without_access_in_every_mode(mode, seeded, client, sync_engine):
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE acs_mode SET mode = :mode"), {"mode": mode})

    with as_user(load_user(seeded.users["X"])):
        response = client.get(f"/v1/assistants/slug/{_slug('P')}", params={"project": ALPHA})

    assert response.status_code == 401
    assert response.json() == HOST_DENIAL
    assert "acs_code" not in response.text
