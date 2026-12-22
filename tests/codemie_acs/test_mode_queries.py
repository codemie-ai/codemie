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
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from codemie.configs.logger import logger
from codemie.rest_api.main import app
from codemie.service.user.authentication_service import clear_auth_token_cache
from codemie_acs.rest_api.schemas import AcsMode
from tests.codemie_acs.capture import statements
from tests.codemie_acs.login import idp_headers
from tests.codemie_acs.parity_cases import ALL_ABILITIES
from tests.codemie_acs.seed import seed
from tests.codemie_acs.test_baselines import _detail

CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
SITE_SUFFIX = "/assistants/id/{assistant_id}"
CHECK_FAILED_PREFIX = "acs_check_failed:"


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


@pytest_asyncio.fixture
async def client():
    clear_auth_token_cache()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://acs.test") as http:
        yield http
    clear_auth_token_cache()


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[str, int]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.getMessage(), record.levelno))


@pytest.fixture
def check_failures():
    handler = _Capture()
    logger.handlers.insert(0, handler)
    try:
        yield lambda: [message for message, level in handler.records if message.startswith(CHECK_FAILED_PREFIX)]
    finally:
        logger.removeHandler(handler)


def _mode_statements(executed: list[str]) -> list[str]:
    return [statement for statement in executed if "acs_mode" in statement]


def _assert_one_failure_line(lines: list[str]) -> None:
    assert len(lines) == 1
    line = lines[0]
    assert line.startswith(f"{CHECK_FAILED_PREFIX} site=")
    site = line.removeprefix(f"{CHECK_FAILED_PREFIX} site=").split(", cause=")[0]
    assert site.endswith(SITE_SUFFIX)
    assert line.endswith(", domain=acs")


@pytest.mark.asyncio
async def test_detail_request_reads_the_mode_row_once(monkeypatch, seeded, client):
    headers = idp_headers(monkeypatch, seeded.users["O"])

    with statements() as executed:
        response = await _detail(client, seeded.assistant_id("P"), headers)

    assert response.status_code == 200
    assert response.json()["user_abilities"] == ALL_ABILITIES
    assert len(_mode_statements(executed)) == 1, executed


@pytest.mark.asyncio
async def test_shadow_gives_the_check_failed_response(
    monkeypatch,
    seeded,
    client,
    sync_engine,
    check_failures,
):
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE acs_mode SET mode = :mode"), {"mode": AcsMode.SHADOW})

    response = await _detail(client, seeded.assistant_id("P"), idp_headers(monkeypatch, seeded.users["O"]))

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    _assert_one_failure_line(check_failures())


@pytest.mark.asyncio
async def test_broken_mode_read_gives_the_check_failed_response(
    monkeypatch,
    seeded,
    client,
    sync_engine,
    check_failures,
):
    with sync_engine.begin() as conn:
        conn.execute(text("ALTER TABLE acs_mode RENAME TO acs_mode_gone"))

    response = await _detail(client, seeded.assistant_id("P"), idp_headers(monkeypatch, seeded.users["O"]))

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    _assert_one_failure_line(check_failures())
