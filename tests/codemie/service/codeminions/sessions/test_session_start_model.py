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

"""The stored session model rides in ``session.start`` as an optional ``model``, only on a fresh start (AC23-26, AC29)."""

from __future__ import annotations

import pytest
from sqlmodel import SQLModel

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
    SnapshotReason,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions import service as service_module
from codemie.service.codeminions.sessions.egress import GitIntegration
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.service.codeminions.sessions.conftest import DrainingSnapshotEngine
from codemie.service.codeminions.sessions.replace import ReplaceOutcome, ReplaceRequest
from tests.codemie.service.codeminions.sessions.test_replace import _resuming, _row
from tests.codemie.service.codeminions.sessions.test_service_restore import (
    _in_work,
    _stopped,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsOwnerLease.__table__,
]
USER = User(id="admin-1", username="admin")
MODEL = "claude-sonnet-4-5"


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


@pytest.fixture
def snapshots(repo, fake_runtime, fake_host):
    return DrainingSnapshotEngine(repo, fake_runtime, fake_host)


def _starts(fake_host) -> list[tuple]:
    return [call for call in fake_host.calls if call[0] == "send" and call[2] == "session.start"]


async def test_session_start_model_is_sent_verbatim_when_the_session_has_one(service, fake_host):
    await service.start(USER, StartRequest("task", {}, model=MODEL))

    (call,) = _starts(fake_host)
    assert call[3]["model"] == MODEL


@pytest.mark.parametrize("model", [None, ""])
async def test_session_start_model_key_is_absent_for_no_or_empty_model(service, fake_host, model):
    await service.start(USER, StartRequest("task", {}, model=model))

    (call,) = _starts(fake_host)
    assert "model" not in call[3]


async def test_session_start_with_model_passes_the_contract_check(service, fake_host):
    await service.start(USER, StartRequest("task", {}, model=MODEL))

    (call,) = _starts(fake_host)
    FakeRouter().client().check_message("m-1", "session.start", call[3], version=contract_module.current())


async def test_session_start_carries_no_real_credential(service, fake_host, monkeypatch):
    git = [GitIntegration("set-1", "https", "gitlab.example.com", 443)]
    monkeypatch.setattr(service_module, "session_git_integrations", lambda user_id, project, setting_ids: git)

    await service.start(USER, StartRequest("task", {}, model=MODEL))

    (call,) = _starts(fake_host)
    assert "Bearer placeholder" in repr(call[3])
    assert call[3]["model"] == MODEL


async def test_restore_sends_no_second_session_start(service, repo, snapshots, fake_port, fake_host):
    session_id, old = await _in_work(service, repo, snapshots, fake_port, fake_host)
    repo_session = repo.get(session_id)
    assert repo_session.state == SessionState.WORK
    del fake_port.actors[old]
    fake_host.calls.clear()

    await service.restore(session_id)

    assert _starts(fake_host) == []


async def test_continue_sends_no_second_session_start(service, repo, snapshots, fake_port, fake_host):
    session_id = await _stopped(service, repo, snapshots, fake_port, fake_host)

    await service.continue_session(session_id)

    assert _starts(fake_host) == []


async def test_replace_sends_no_second_session_start(snapshots, repo, engine, fake_port, fake_host):
    session_id = await _resuming(repo, fake_port)
    source = _row(engine, session_id, SnapshotReason.PHASE_SWITCH)

    outcome = await snapshots.replace(session_id, ReplaceRequest(source, agent_allowed=True))

    assert outcome == ReplaceOutcome.REPLACED
    assert _starts(fake_host) == []


PLUGINS = [{"marketplace": "https://gitlab.example.com/grp/market", "plugin": "review-tools"}]


async def test_session_start_sends_instructions_and_plugins_as_top_level_keys(service, fake_host):
    await service.start(USER, StartRequest("task", {}, instructions="Be brief.", plugins=PLUGINS))

    (call,) = _starts(fake_host)
    assert call[3]["instructions"] == "Be brief."
    assert call[3]["plugins"] == PLUGINS
    assert "instructions" not in call[3].get("configuration", {})
    FakeRouter().client().check_message("m-1", "session.start", call[3], version=contract_module.current())


@pytest.mark.parametrize("instructions", [None, "", "   "])
async def test_session_start_omits_blank_instructions_and_empty_plugins(service, fake_host, instructions):
    await service.start(USER, StartRequest("task", {}, instructions=instructions, plugins=[]))

    (call,) = _starts(fake_host)
    assert "instructions" not in call[3]
    assert "plugins" not in call[3]


async def test_session_start_names_instructions_when_they_overflow_the_message_with_plugins(
    service, fake_host, monkeypatch
):
    from codemie.service.codeminions.channel.errors import MessageTooLarge
    from codemie.service.codeminions.sessions.service import SessionTooLarge

    def check(kind, payload):
        if "instructions" in payload:
            raise MessageTooLarge("too large")

    monkeypatch.setattr(fake_host, "check", check)

    with pytest.raises(SessionTooLarge) as caught:
        await service.start(USER, StartRequest("task", {}, instructions="Be brief.", plugins=PLUGINS))

    assert "instructions" in str(caught.value)
    assert fake_host.calls == []


async def test_session_start_too_large_without_instructions_keeps_the_generic_message(service, fake_host, monkeypatch):
    from codemie.service.codeminions.channel.errors import MessageTooLarge
    from codemie.service.codeminions.sessions.service import SessionTooLarge

    def check(kind, payload):
        raise MessageTooLarge("too large")

    monkeypatch.setattr(fake_host, "check", check)

    with pytest.raises(SessionTooLarge) as caught:
        await service.start(USER, StartRequest("task", {}, instructions="Be brief.", plugins=PLUGINS))

    assert "instructions" not in str(caught.value)
