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

import json
import logging
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from codemie.configs.logger import logger
from codemie.core.ability import Ability
from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant
from codemie_acs.legacy.adapter import LegacyAdapter
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from tests.codemie_acs.capture import statements
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.parity_cases import LIST_CASES, PERSONAL, ListCase
from tests.codemie_acs.seed import Seeded, seed

MODES = [("legacy", "legacy")]
IMPLEMENTATIONS = {"legacy": LegacyAdapter}
LIST_SITE = "/v1/assistants"
CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
CHECK_FAILED_PREFIX = "acs_check_failed:"


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


@pytest.fixture
def client():
    return TestClient(app)


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())


@pytest.fixture
def check_failures():
    handler = _Capture()
    logger.handlers.insert(0, handler)
    try:
        yield lambda: [message for message in handler.records if message.startswith(CHECK_FAILED_PREFIX)]
    finally:
        logger.removeHandler(handler)


def _project_value(project: str, seeded: Seeded) -> str:
    if project.startswith(PERSONAL):
        return seeded.personal_project(project.removeprefix(PERSONAL))
    return project


def _params(case: ListCase, seeded: Seeded) -> dict[str, str | int]:
    params: dict[str, str | int] = {"per_page": case.per_page}
    if case.scope:
        params["scope"] = case.scope
    if isinstance(case.project, tuple):
        params["filters"] = json.dumps({"project": [_project_value(project, seeded) for project in case.project]})
    elif case.project:
        params["filters"] = json.dumps({"project": _project_value(case.project, seeded)})
    return params


def _all_pages(client: TestClient, params: dict[str, str | int]) -> tuple[list[dict], list[dict]]:
    first = client.get("/v1/assistants", params={**params, "page": 0})
    assert first.status_code == 200, first.text
    body = first.json()
    pages = [body]
    for page in range(1, body["pagination"]["pages"]):
        response = client.get("/v1/assistants", params={**params, "page": page})
        assert response.status_code == 200, response.text
        pages.append(response.json())
    return pages, [entry for page in pages for entry in page["data"]]


@pytest.mark.parametrize(("mode", "implementation"), MODES)
@pytest.mark.parametrize("case", LIST_CASES, ids=[case.id for case in LIST_CASES])
def test_list_route_returns_the_result_of_today(mode, implementation, case, seeded, client, sync_engine):
    _set_mode(sync_engine, mode)

    with as_user(load_user(seeded.users[case.user])):
        pages, entries = _all_pages(client, _params(case, seeded))

    assert isinstance(facade.implementation(AcsMode(mode)), IMPLEMENTATIONS[implementation])
    ids = [entry["id"] for entry in entries]
    keys = {seeded.assistant_key(assistant_id) for assistant_id in ids}
    abilities = {seeded.assistant_key(entry["id"]): entry["user_abilities"] for entry in entries}

    assert len(ids) == len(set(ids))
    assert None not in keys
    assert keys == case.assistants
    assert pages[0]["pagination"]["total"] == case.total
    assert pages[0]["pagination"]["pages"] == case.pages
    assert all(len(page["data"]) <= case.per_page for page in pages)
    for key, expected in case.abilities.items():
        assert abilities[key] == expected


def test_legacy_list_builds_one_ability_for_the_page_and_gives_its_abilities(seeded, client, sync_engine):
    _set_mode(sync_engine, "legacy")
    user = load_user(seeded.users["G"])

    with as_user(user), patch.object(Ability, "__init__", autospec=True, side_effect=Ability.__init__) as built:
        response = client.get(LIST_SITE)

    assert response.status_code == 200, response.text
    assert built.call_count == 1
    expected = Ability(user)
    entries = response.json()["data"]
    assert entries
    for entry in entries:
        held = expected.list(Assistant.get_by_id(entry["id"]))
        assert entry["user_abilities"] == [action.value for action in held]


def _set_mode(sync_engine, mode: str) -> None:
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE acs_mode SET mode = :mode"), {"mode": mode})


def _mode_reads(executed: list[str]) -> list[str]:
    return [statement for statement in executed if "acs_mode" in statement]


def _assert_one_list_failure(response, lines: list[str]) -> None:
    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert len(lines) == 1
    assert lines[0].startswith(f"{CHECK_FAILED_PREFIX} site={LIST_SITE}, cause=")
    assert lines[0].endswith(", domain=acs")


def test_list_gives_the_check_failed_response_in_shadow(seeded, client, sync_engine, check_failures):
    _set_mode(sync_engine, AcsMode.SHADOW)

    with as_user(load_user(seeded.users["G"])):
        response = client.get(LIST_SITE)

    _assert_one_list_failure(response, check_failures())


def test_list_gives_the_check_failed_response_on_a_mode_read_error(seeded, client, sync_engine, check_failures):
    with sync_engine.begin() as conn:
        conn.execute(text("ALTER TABLE acs_mode RENAME TO acs_mode_gone"))

    with as_user(load_user(seeded.users["G"])):
        response = client.get(LIST_SITE)

    _assert_one_list_failure(response, check_failures())


def test_templates_scope_gives_200_with_a_shadow_row_and_reads_no_mode(seeded, client, sync_engine, check_failures):
    _set_mode(sync_engine, AcsMode.SHADOW)
    reader = load_user(seeded.users["G"])

    with as_user(reader), statements() as executed:
        response = client.get(LIST_SITE, params={"scope": "templates"})

    assert response.status_code == 200, response.text
    assert response.json()["data"]
    assert _mode_reads(executed) == []
    assert check_failures() == []
