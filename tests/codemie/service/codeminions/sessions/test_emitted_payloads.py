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

"""Every payload the backend emits conforms to the pinned contract schema (AC10)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlmodel import SQLModel

from codemie.configs import config
from codemie.service.codeminions.sessions import agent_load_timeout

from codemie.service.codeminions.channel.content import MessageContent
from codemie.clients.codeminions_contract import contract as contract_module
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel.errors import InvalidRequest
from codemie.service.codeminions.channel.outbox import agent_message
from codemie.service.codeminions.sessions.messages import SessionMessages
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
]
CONFIG = {
    "repositories": [{"name": "api", "url": "u"}, {"name": "web", "url": "u", "branch": "main"}],
    "setup": "make deps",
}


def _check(kind: str, payload: dict) -> None:
    FakeRouter().client().check_message("m-1", kind, payload, version=contract_module.current())


@pytest.fixture
def service(fake_runtime, fake_host):
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield CodeMinionsSessionService(CodeMinionsSessionRepository(engine=engine), fake_runtime, fake_host)
    engine.dispose()


@pytest.mark.parametrize("configuration", [{}, CONFIG])
async def test_session_start_sent_by_start_conforms(service, fake_host, configuration):
    await service.start(User(id="admin-1", username="admin"), StartRequest("fix the build", configuration))

    [payload] = [call[3] for call in fake_host.calls if call[0] == "send" and call[2] == "session.start"]
    _check("session.start", payload)


async def test_session_agent_conforms():
    message = agent_message("b-1", "fix the build", 0)

    _check(message.kind, message.payload)


async def test_session_agent_without_a_task_breaks_the_contract():
    with pytest.raises(InvalidRequest):
        _check("session.agent", {})


async def test_session_message_sent_by_send_message_conforms():
    messages = SessionMessages(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    messages._deliver = AsyncMock()

    await messages.send_message("s-1", MessageContent.of_text("please also add tests"))

    [(_, kind, payload)] = [call.args for call in messages._deliver.await_args_list]
    _check(kind, payload)


PLUGINS = [{"marketplace": "official", "plugin": "lint"}]


async def test_session_start_carries_top_level_plugins_and_instructions_and_conforms(service, fake_host):
    request = StartRequest("fix the build", CONFIG, instructions="Be brief.", plugins=PLUGINS)
    await service.start(User(id="admin-1", username="admin"), request)

    [payload] = [call[3] for call in fake_host.calls if call[0] == "send" and call[2] == "session.start"]
    assert payload["instructions"] == "Be brief."
    assert payload["plugins"] == PLUGINS
    _check("session.start", payload)


@pytest.mark.parametrize("instructions, plugins", [(None, None), ("", []), ("  \n\t", [])])
async def test_session_start_omits_blank_instructions_and_empty_plugins(service, fake_host, instructions, plugins):
    request = StartRequest("fix the build", CONFIG, instructions=instructions, plugins=plugins)
    await service.start(User(id="admin-1", username="admin"), request)

    [payload] = [call[3] for call in fake_host.calls if call[0] == "send" and call[2] == "session.start"]
    assert "instructions" not in payload
    assert "plugins" not in payload


async def test_session_start_keeps_instructions_and_plugins_out_of_the_configuration(service, fake_host):
    request = StartRequest("fix the build", CONFIG, instructions="Be brief.", plugins=PLUGINS)
    view = await service.start(User(id="admin-1", username="admin"), request)

    assert view.configuration == CONFIG


def _start_payload_of(fake_host) -> dict:
    [payload] = [call[3] for call in fake_host.calls if call[0] == "send" and call[2] == "session.start"]
    return payload


async def test_session_start_carries_the_agent_load_timeout_900_s_by_default_and_conforms(service, fake_host):
    await service.start(User(id="admin-1", username="admin"), StartRequest("fix the build", CONFIG))

    payload = _start_payload_of(fake_host)
    assert payload["agent_load_timeout_s"] == 900
    _check("session.start", payload)


async def test_session_start_holds_the_host_only_for_a_session_started_to_take_files(service, fake_host):
    await service.start(User(id="admin-1", username="admin"), StartRequest("fix", {**CONFIG, "files_first": True}))

    payload = _start_payload_of(fake_host)
    assert payload["hold"] is True
    _check("session.start", payload)


async def test_session_start_has_no_hold_otherwise(service, fake_host):
    await service.start(User(id="admin-1", username="admin"), StartRequest("fix", CONFIG))

    assert "hold" not in _start_payload_of(fake_host)


async def test_session_start_carries_the_configured_agent_load_timeout(service, fake_host, monkeypatch):
    monkeypatch.setattr(config, "CODEMINIONS_AGENT_LOAD_TIMEOUT_S", 1200)

    await service.start(User(id="admin-1", username="admin"), StartRequest("fix the build", CONFIG))

    assert _start_payload_of(fake_host)["agent_load_timeout_s"] == 1200


@pytest.mark.parametrize("value", [0, -5, 3601, 10**9, True, "900", 12.5, None])
async def test_an_invalid_agent_load_timeout_is_the_default_with_a_warning(service, fake_host, monkeypatch, value):
    warnings: list[str] = []
    monkeypatch.setattr(config, "CODEMINIONS_AGENT_LOAD_TIMEOUT_S", value)
    monkeypatch.setattr(agent_load_timeout.logger, "warning", warnings.append)

    await service.start(User(id="admin-1", username="admin"), StartRequest("fix the build", CONFIG))

    assert _start_payload_of(fake_host)["agent_load_timeout_s"] == 900
    assert any("CODEMINIONS_AGENT_LOAD_TIMEOUT_S" in line for line in warnings)
