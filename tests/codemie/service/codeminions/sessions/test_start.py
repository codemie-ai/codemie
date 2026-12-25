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

"""S0 start and list carry the assistant, the chat and the model (plan s1-3 task 5)."""

from __future__ import annotations

import asyncio

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsOwnerLease,
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOutboxMessage,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionState,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions.refusals import ChatHasSession
from codemie.service.codeminions.sessions import service as service_module
from codemie.service.codeminions.sessions import session_inserted as inserted_module
from codemie.service.codeminions.sessions.replace import PolicyStep
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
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
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
]
USER = User(id="u-1", username="u1")
CONFIG = {"repository": "https://example.invalid/repo.git"}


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


def _request(conversation_id="c-1", **extra) -> StartRequest:
    return StartRequest("task", CONFIG, assistant_id="a-1", conversation_id=conversation_id, model="m-1", **extra)


def _events(engine, session_id):
    with Session(engine) as db:
        return list(
            db.exec(
                select(CodeMinionsSessionEvent)
                .where(CodeMinionsSessionEvent.session_id == session_id)
                .order_by(CodeMinionsSessionEvent.ordinal)
            ).all()
        )


async def test_start_stores_assistant_conversation_and_model(service, repo):
    view = await service.start(USER, _request())

    row = repo.get(view.id)
    assert (row.assistant_id, row.conversation_id, row.model) == ("a-1", "c-1", "m-1")


async def test_second_start_on_conversation_raises_chat_has_session(service, repo):
    await service.start(USER, _request())

    with pytest.raises(ChatHasSession):
        await service.start(USER, _request())

    assert len(repo.list()) == 1


async def test_concurrent_starts_on_one_conversation_one_wins(service, repo):
    results = await asyncio.gather(
        service.start(USER, _request()), service.start(USER, _request()), return_exceptions=True
    )

    assert sum(isinstance(r, ChatHasSession) for r in results) == 1
    assert sum(not isinstance(r, BaseException) for r in results) == 1
    assert len(repo.list()) == 1


async def test_first_message_is_lowest_ordinal(service, engine, fake_port):
    seen = {}
    original_create = fake_port.create

    async def create(name, template=None, snapshot=None):
        with Session(engine) as db:
            seen["at_create"] = [e.kind for e in db.exec(select(CodeMinionsSessionEvent)).all()]
        return await original_create(name, template=template, snapshot=snapshot)

    fake_port.create = create

    view = await service.start(USER, _request(first_message="hello"))

    assert seen["at_create"] == ["user.message"]  # committed before the launch
    events = CodeMinionsEventRepository(engine=engine)
    events.open_generation(view.id, 0, "st-1", 0)
    events.store_events(
        view.id,
        1,
        [{"seq": 1, "time": "2026-11-22T10:00:00Z", "kind": "agent.update", "source": "agent", "payload": {}}],
    )
    rows = _events(engine, view.id)
    assert [e.kind for e in rows] == ["user.message", "agent.update"]
    assert rows[0].payload == {
        "text": "hello",
        "content": [{"type": "text", "text": "hello"}],
        "options": {"model": "m-1"},
    }
    assert rows[0].ordinal < rows[1].ordinal


async def test_first_message_records_the_model_the_session_starts_on(service, engine):
    view = await service.start(USER, _request(first_message="hello"))

    [first] = _events(engine, view.id)
    assert first.payload["options"] == {"model": "m-1"}  # session_model reads it back, no fallback to the column


async def test_start_without_first_message_writes_no_event(service, engine):
    view = await service.start(USER, _request())

    assert _events(engine, view.id) == []


async def test_list_filters_by_conversation_and_assistant(service):
    first = await service.start(USER, _request("c-1"))
    second = await service.start(USER, StartRequest("t", CONFIG, assistant_id="a-2", conversation_id="c-2"))
    plain = await service.start(USER, StartRequest("t", CONFIG))
    other = await service.start(User(id="u-2", username="u2"), _request("c-3"))

    assert [v.id for v in service.list(USER.id, owned_only=True)] == [second.id, first.id]
    assert [v.id for v in service.list(USER.id)] == [plain.id, second.id, first.id]
    assert [v.id for v in service.list(USER.id, conversation_id="c-1")] == [first.id]
    assert [v.id for v in service.list(USER.id, assistant_id="a-2")] == [second.id]
    assert [v.id for v in service.list(None, assistant_id="a-1")] == [other.id, first.id]


# --- the session-inserted slot (EPMCDME-17754 AR-2) -------------------------------------------------------------------


async def test_the_session_inserted_slot_runs_after_the_insert_and_before_the_launch(
    service, engine, fake_port, monkeypatch
):
    """The bridge's second claim of a first message runs once its session and first ``user.message`` are written."""
    calls = []
    monkeypatch.setattr(
        inserted_module,
        "_session_inserted",
        lambda conversation_id, session_id: calls.append((conversation_id, session_id, _events(engine, session_id))),
    )
    original_create = fake_port.create
    seen = {}

    async def create(name, template=None, snapshot=None):
        seen["calls_at_create"] = len(calls)
        return await original_create(name, template=template, snapshot=snapshot)

    fake_port.create = create

    view = await service.start(USER, _request(first_message="hello"))

    assert [(c, s) for c, s, _ in calls] == [("c-1", view.id)]
    assert [e.kind for e in calls[0][2]] == ["user.message"]
    assert seen["calls_at_create"] == 1


async def test_the_session_inserted_slot_skips_a_session_with_no_conversation(service, monkeypatch):
    calls = []
    monkeypatch.setattr(inserted_module, "_session_inserted", lambda *args: calls.append(args))

    await service.start(USER, StartRequest("t", CONFIG))

    assert calls == []


async def test_an_unset_session_inserted_slot_is_skipped(service, repo, monkeypatch):
    monkeypatch.setattr(inserted_module, "_session_inserted", None)

    view = await service.start(USER, _request(first_message="hello"))

    assert repo.get(view.id).conversation_id == "c-1"


async def test_a_failing_session_inserted_slot_is_logged_and_the_start_goes_on(service, repo, monkeypatch):
    def failing(conversation_id, session_id):
        raise RuntimeError("boom")

    monkeypatch.setattr(inserted_module, "_session_inserted", failing)
    warnings = []
    monkeypatch.setattr(inserted_module.logger, "warning", warnings.append)

    view = await service.start(USER, _request(first_message="hello"))

    assert repo.get(view.id).state != SessionState.FAILED
    assert any(view.id in line and "RuntimeError" in line for line in warnings)


async def test_set_session_inserted_hook_fills_the_slot(monkeypatch):
    monkeypatch.setattr(inserted_module, "_session_inserted", None)

    def hook(conversation_id, session_id):
        return None

    inserted_module.set_session_inserted_hook(hook)

    assert inserted_module._session_inserted is hook  # noqa: SLF001


# --- a failed egress policy step frees the slot (review item 6) -------------------------------------------------------


def _policy_step(monkeypatch, step: PolicyStep) -> None:
    async def apply(port, session_id, actor):
        return step

    monkeypatch.setattr(service_module, "apply_egress_policy", apply)


async def test_a_failed_policy_step_with_the_actor_deleted_ends_the_binding_and_fails_the_session(
    service, repo, monkeypatch
):
    _policy_step(monkeypatch, PolicyStep.FAILED)

    view = await service.start(USER, _request())

    assert repo.get(view.id).state == SessionState.FAILED
    assert repo.open_binding(view.id) is None


async def test_an_undeleted_policy_step_fails_the_session_but_keeps_the_binding_open(service, repo, monkeypatch):
    _policy_step(monkeypatch, PolicyStep.UNDELETED)

    view = await service.start(USER, _request())

    assert repo.get(view.id).state == SessionState.FAILED
    assert repo.open_binding(view.id) is not None
