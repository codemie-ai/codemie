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

import re
from datetime import datetime
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, status
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import extended_http_exception_handler
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.routers.assistant import catalog
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.testing import acs_seam, authenticate_as

READER_PROJECT = "demo"
READER_ID = "reader-1"
PRIVATE = "000000000000000000000000000000d3"
SHARED = "000000000000000000000000000000d2"


@pytest.fixture
def reader(monkeypatch) -> User:
    monkeypatch.setattr(config, "ENV", "development")
    return User(id=READER_ID, username="reader", name="Reader", project_names=[READER_PROJECT])


@pytest.fixture
def session():
    with patch("codemie.service.assistant.assistant_repository.Session") as session_class:
        session = MagicMock()
        session_class.return_value.__enter__.return_value = session
        yield session


def _assistant(assistant_id: str) -> Assistant:
    moment = datetime(2026, 1, 1, 12, 0, 0)
    return Assistant(
        id=assistant_id,
        name=f"assistant-{assistant_id[-2:]}",
        description="d",
        system_prompt="s",
        project=READER_PROJECT,
        creator="colleague-1",
        date=moment,
        update_date=moment,
    )


def _list(user: User, **params):
    app = FastAPI()
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    bootstrap.install(app)
    app.include_router(catalog.router, prefix="/v1")
    app.dependency_overrides[authenticate] = authenticate_as(user)
    response = TestClient(app).get("/v1/assistants", params=params)
    assert response.status_code == status.HTTP_200_OK, response.text
    return response.json()


def _executed_sql(session: MagicMock) -> list[str]:
    return [str(call.args[0].compile(dialect=postgresql.dialect())) for call in session.exec.call_args_list]


def test_list_seam_allow_gives_the_page_rows(session, reader):
    session.exec.return_value.one.return_value = 3
    session.exec.return_value.all.side_effect = [[_assistant(PRIVATE), _assistant(SHARED)], []]

    body = _list(reader, per_page=2, page=0)

    assert [entry["id"] for entry in body["data"]] == [PRIVATE, SHARED]
    assert body["pagination"] == {"page": 0, "per_page": 2, "total": 3, "pages": 2}


def test_list_seam_denial_gives_an_empty_list(session, reader):
    session.exec.return_value.one.return_value = 0
    session.exec.return_value.all.side_effect = [[], []]

    with acs_seam(verdict=False):
        body = _list(reader)

    assert body == {"data": [], "pagination": {"page": 0, "per_page": 12, "total": 0, "pages": 0}}
    count_sql, page_sql = _executed_sql(session)[:2]
    assert "WHERE false" in count_sql
    assert "WHERE false" in page_sql


LEGACY_AND_ENFORCE = [AcsMode.LEGACY, AcsMode.ENFORCE]
PAGE_VERBS = ["VIEW", "USE", "EDIT", "MANAGE"]
FALSE_ARM = re.compile(r"(WHERE|AND) false\b")


def _page_rows(mode: AcsMode, assistants: list[Assistant]) -> list:
    if mode is AcsMode.ENFORCE:
        return [(assistant, PAGE_VERBS) for assistant in assistants]
    return assistants


@pytest.mark.parametrize("mode", LEGACY_AND_ENFORCE)
def test_list_seam_true_holds_the_true_arm_in_both_statements(session, reader, mode):
    session.exec.return_value.one.return_value = 2
    session.exec.return_value.all.side_effect = [_page_rows(mode, [_assistant(PRIVATE), _assistant(SHARED)]), []]

    with acs_seam(verdict=True, mode=mode):
        body = _list(reader)

    count_sql, page_sql = _executed_sql(session)[:2]
    assert [entry["id"] for entry in body["data"]] == [PRIVATE, SHARED]
    assert not FALSE_ARM.search(count_sql)
    assert not FALSE_ARM.search(page_sql)


@pytest.mark.parametrize("mode", LEGACY_AND_ENFORCE)
def test_list_seam_false_holds_the_false_arm_and_gives_an_empty_list(session, reader, mode):
    session.exec.return_value.one.return_value = 0
    session.exec.return_value.all.side_effect = [[], []]

    with acs_seam(verdict=False, mode=mode):
        body = _list(reader)

    count_sql, page_sql = _executed_sql(session)[:2]
    assert body["data"] == []
    assert FALSE_ARM.search(count_sql)
    assert FALSE_ARM.search(page_sql)


@pytest.mark.parametrize("verdict", [True, False])
def test_list_seam_enforce_page_statement_holds_the_verbs_array(session, reader, verdict):
    session.exec.return_value.one.return_value = 1
    session.exec.return_value.all.side_effect = [_page_rows(AcsMode.ENFORCE, [_assistant(PRIVATE)]), []]

    with acs_seam(verdict=verdict, mode=AcsMode.ENFORCE):
        _list(reader)

    count_sql, page_sql = _executed_sql(session)[:2]
    assert "AS TEXT[]" in page_sql
    assert "AS TEXT[]" not in count_sql


@pytest.mark.parametrize("verdict", [True, False])
def test_list_seam_legacy_page_statement_holds_no_verbs_array(session, reader, verdict):
    session.exec.return_value.one.return_value = 1
    session.exec.return_value.all.side_effect = [[_assistant(PRIVATE)], []]

    with acs_seam(verdict=verdict, mode=AcsMode.LEGACY):
        _list(reader)

    count_sql, page_sql = _executed_sql(session)[:2]
    assert "AS TEXT[]" not in page_sql
    assert "AS TEXT[]" not in count_sql
