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

"""AC12 on a real PostgreSQL, with two processes: a fenced turn's late end-of-turn history write changes nothing.

Process A (this test) runs assistant turn T1 through the real ``AssistantTurnSender`` with a real listener holding its
process lock and ``turn_owner``'s ``on_down`` hook (the ``fencing`` fixture of ``test_listener_down_fencing_pg``). A's
listener backend is terminated and its reconnects fail (a listener-only loss: A's lock is gone): A fences T1 and
aborts its generation. Process B, a separate Python process on the same throwaway schema, then claims T2 with the
real ``turns.claim`` and the real liveness check, which reads A's lock as gone and takes the conversation over. Only
then does T1's generation make its end-of-turn history write (before it unregisters, as the handlers do): it writes
nothing, and its end clear finds T2. The row holds T2 with no T1 exchange and an unchanged ``update_date``.
Needs ``HOSTED_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pydantic.json import pydantic_encoder
from sqlalchemy import create_engine, event, text
from starlette.requests import Request

from codemie.clients.postgres import PostgresClient
from codemie.core.models import AssistantChatRequest, TokensUsage
from codemie.core.thread import ThreadedGenerator
from codemie.rest_api.models.conversation import Conversation
from codemie.service.conversation import assistant_turns, turns
from codemie.service.conversation.assistant_turns import ASSISTANT_SOURCE, AssistantTurnSender
from codemie.service.conversation.turn_senders import TurnMessage
from codemie.service.conversation_service import ConversationService, UpsertChatHistoryParams
from codemie.service.generation_manager import GenerationManager
from codemie.service.live_wake import process_lock
from tests.codemie.service.conversation.test_feed_idle_queries_pg import _drop_listener_connection
from tests.codemie.service.conversation.test_listener_down_fencing_pg import fencing  # noqa: F401 - the fixture

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not os.environ.get("HOSTED_TEST_DATABASE_URL"),
        reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
    ),
]

CONVERSATION = "c-guard"
USER_ID = "u-1"
T2 = "turn-b"
_REPO = Path(__file__).resolve().parents[4]

# Process B: claims T2 on the schema given as argv[1], with the real liveness check of assistant turns. The database
# URL comes from the inherited environment and is never printed.
_PROCESS_B = """
import os, sys
from sqlalchemy import create_engine, event
from codemie.clients.postgres import PostgresClient
from codemie.service.conversation import assistant_turns, turns
from codemie.service.live_wake import process_lock

schema, conversation, turn_id = sys.argv[1:4]
engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])

@event.listens_for(engine, "connect")
def _search_path(dbapi_connection, _record):
    with dbapi_connection.cursor() as cursor:
        cursor.execute(f"SET search_path TO {schema}")
    dbapi_connection.commit()

PostgresClient.get_engine = staticmethod(lambda: engine)
turns.register_liveness(assistant_turns.ASSISTANT_SOURCE, assistant_turns.turn_alive)
try:
    turns.claim(conversation, turn_id, assistant_turns.ASSISTANT_SOURCE, process_lock.PROCESS_KEY)
except turns.TurnRunning:
    print("TURN_RUNNING")
else:
    print("CLAIMED")
"""


@pytest.fixture
def engine(monkeypatch):
    """A throwaway schema holding the real ``conversations`` table with one conversation; the app's engine."""
    schema = f"guard_{uuid.uuid4().hex[:12]}"
    # The app engine's JSON serializer (``PostgresClient``): the history column holds datetimes.
    engine = create_engine(
        os.environ["HOSTED_TEST_DATABASE_URL"], json_serializer=lambda v: json.dumps(v, default=pydantic_encoder)
    )

    @event.listens_for(engine, "connect")
    def _search_path(dbapi_connection, _record):
        with dbapi_connection.cursor() as cursor:
            cursor.execute(f"SET search_path TO {schema}")
        dbapi_connection.commit()

    with engine.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
        conn.execute(text(f"SET search_path TO {schema}"))
        Conversation.__table__.create(conn)
    monkeypatch.setattr(PostgresClient, "get_engine", lambda: engine)
    monkeypatch.setitem(turns._LIVENESS, ASSISTANT_SOURCE, assistant_turns.turn_alive)
    Conversation(id=CONVERSATION, conversation_id=CONVERSATION, user_id=USER_ID, history=[]).save()
    yield SimpleNamespace(engine=engine, schema=schema)
    with engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


class _Chat:
    """The assistant chat as the handler runs it: the generator registers under the turn id and streams until it is
    closed; then, once ``late_write`` is set, it makes its end-of-turn history write and only then unregisters."""

    def __init__(self, late_write: asyncio.Event) -> None:
        self.late_write = late_write
        self.generators: list[ThreadedGenerator] = []
        self.wrote = asyncio.Event()
        self.error: Exception | None = None

    async def __call__(self, raw_request, assistant_id, background, chat, user, **options):
        turn_id = raw_request.state.uuid
        generator = ThreadedGenerator(request_uuid=turn_id, conversation_id=CONVERSATION)
        self.generators.append(generator)
        GenerationManager().register(CONVERSATION, generator)

        async def body():
            try:
                while not generator.is_closed():
                    await asyncio.sleep(0.01)
                    yield '{"generated_chunk": "x", "last": false}'
            finally:
                try:
                    await asyncio.wait_for(self.late_write.wait(), 60)
                    await asyncio.to_thread(_end_of_turn_write, turn_id)
                except Exception as error:  # noqa: BLE001 - reported by the test
                    self.error = error
                finally:
                    self.wrote.set()
                    GenerationManager().unregister(CONVERSATION, generator)

        return SimpleNamespace(body_iterator=body())


def _end_of_turn_write(turn_id: str) -> None:
    user = MagicMock(id=USER_ID)
    user.name = "user"
    with (
        patch("codemie.service.conversation_service.AgentWorkspaceService") as workspace,
        patch.object(ConversationService, "_handle_turn_completion"),  # metrics and naming: not this test's tables
    ):
        workspace.return_value.turn_artifact_tokens.return_value = []
        ConversationService.upsert_chat_history(
            UpsertChatHistoryParams(
                request=AssistantChatRequest(conversation_id=CONVERSATION, text="hi", history=[], file_names=[]),
                assistant=MagicMock(id="a-1", project="p", llm_model_type="m"),
                user=user,
                assistant_response="T1's late answer",
                tokens_usage=TokensUsage(input_tokens=0, output_tokens=0, money_spent=0.0),
                request_id=turn_id,
                in_progress=False,
            )
        )


def _message() -> TurnMessage:
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": {"uuid": "req-9"}})
    return TurnMessage(
        conversation_id=CONVERSATION,
        assistant=SimpleNamespace(id="a-1", type="Chat"),
        user=SimpleNamespace(id=USER_ID),
        chat=AssistantChatRequest(text="hi"),
        request=request,
    )


def _row(engine) -> tuple:
    with engine.begin() as conn:
        return conn.execute(
            text("SELECT active_turn_id, active_turn_owner, history, update_date FROM conversations WHERE id = :c"),
            {"c": CONVERSATION},
        ).one()


async def _process_b_claims(schema: str) -> str:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(_REPO / "src"), str(_REPO)])}
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", _PROCESS_B, schema, CONVERSATION, T2],
        env=env,
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()[-1]


async def _settled(predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_a_fenced_turns_late_history_write_after_another_process_claimed_changes_nothing_pg(
    engine,
    fencing,  # noqa: F811 - the shared fixture
    monkeypatch,
):
    from codemie.rest_api.routers.assistant import execution  # noqa: PLC0415

    late_write = asyncio.Event()
    chat = _Chat(late_write)
    monkeypatch.setattr(execution, "ask_assistant_by_id_admitted", chat)
    lines = await AssistantTurnSender().send(_message())
    reader = asyncio.create_task(_drain(lines))
    try:
        [generator] = chat.generators
        t1 = generator.request_uuid
        before = _row(engine.engine)
        assert (before.active_turn_id, before.active_turn_owner) == (t1, process_lock.PROCESS_KEY)
        assert process_lock.holds_lock()

        async def refused(_timeout):
            raise OSError("the listener's database is unreachable")

        fencing.listener._connect = refused  # its reconnects fail: A's lock stays released
        await _drop_listener_connection(fencing.listener)
        await _settled(generator.is_closed)  # the fencing abort
        assert turns.owned(t1).fenced is True

        assert await _process_b_claims(engine.schema) == "CLAIMED"
        claimed = _row(engine.engine)
        assert claimed.active_turn_id == T2
        assert claimed.active_turn_owner != process_lock.PROCESS_KEY

        late_write.set()  # T1's generation now makes its end-of-turn write, then unregisters (its end clear)
        await asyncio.wait_for(chat.wrote.wait(), 10)
        assert chat.error is None, repr(chat.error)
        await _settled(reader.done)
        await _settled(lambda: turns.owned(t1) is None)

        after = _row(engine.engine)
        assert after.active_turn_id == T2  # T1's end clear found T2 and left it
        assert after.active_turn_owner == claimed.active_turn_owner
        assert after.history == claimed.history == []  # no T1 exchange landed after T2 started
        assert after.update_date == claimed.update_date
    finally:
        late_write.set()
        reader.cancel()


async def _drain(lines) -> list[str]:
    return [line async for line in lines]
