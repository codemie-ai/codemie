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
from sqlalchemy import text

from codemie_acs.rest_api.schemas import AcsMode
from tests.codemie_acs.capture import statements
from tests.codemie_acs.login import idp_headers
from tests.codemie_acs.parity_cases import ALL_ABILITIES
from tests.codemie_acs.test_baselines import _detail

CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
SITE_SUFFIX = "/assistants/id/{assistant_id}"
CHECK_FAILED_PREFIX = "acs_check_failed:"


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
async def test_detail_request_reads_the_mode_row_once(monkeypatch, seeded, async_client):
    headers = idp_headers(monkeypatch, seeded.users["O"])

    with statements() as executed:
        response = await _detail(async_client, seeded.assistant_id("P"), headers)

    assert response.status_code == 200
    assert response.json()["user_abilities"] == ALL_ABILITIES
    assert len(_mode_statements(executed)) == 1, executed


@pytest.mark.asyncio
async def test_shadow_gives_the_check_failed_response(
    monkeypatch,
    seeded,
    async_client,
    sync_engine,
    check_failures,
):
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE acs_mode SET mode = :mode"), {"mode": AcsMode.SHADOW})

    response = await _detail(async_client, seeded.assistant_id("P"), idp_headers(monkeypatch, seeded.users["O"]))

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    _assert_one_failure_line(check_failures())


@pytest.mark.asyncio
async def test_broken_mode_read_gives_the_check_failed_response(
    monkeypatch,
    seeded,
    async_client,
    sync_engine,
    check_failures,
):
    with sync_engine.begin() as conn:
        conn.execute(text("ALTER TABLE acs_mode RENAME TO acs_mode_gone"))

    response = await _detail(async_client, seeded.assistant_id("P"), idp_headers(monkeypatch, seeded.users["O"]))

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    _assert_one_failure_line(check_failures())
