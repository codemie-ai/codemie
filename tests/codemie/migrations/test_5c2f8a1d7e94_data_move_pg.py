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

"""The conversation_decisions migration's data move on a real Postgres.

A throwaway schema holds the tables as they were before 5c2f8a1d7e94 (``conversations`` and the pause table with its
``items``); ``upgrade()`` runs on it through a bound alembic ``op``. A pause moves only when every shown call has its
own ``thought_id``; any other pause stays a legacy row, readable from ``items``.
Live only: HOSTED_TEST_DATABASE_URL names the server.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import uuid
from collections.abc import Iterator

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text

MODULE = "external.alembic.versions.5c2f8a1d7e94_conversation_decisions"
PG_URL = os.environ.get("HOSTED_TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(not PG_URL, reason="HOSTED_TEST_DATABASE_URL is not set: no database to run against")

_TABLES = (
    "CREATE TABLE conversations (id text PRIMARY KEY, history jsonb)",
    "CREATE TABLE conversation_pending_tool_calls ("
    "conversation_id text PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE, "
    "root_assistant_id text, history_index integer, original_user_message text, "
    "items jsonb, thoughts jsonb, payload jsonb)",
)


def _call(thought_id: str | None, tool: str = "search", **flags: bool) -> dict:
    return {"thought_id": thought_id, "event": {"tool_name": tool, "tool_args": {"q": tool}}, **flags}


@pytest.fixture
def connection() -> Iterator:
    schema = f"mig_5c2f_{uuid.uuid4().hex[:12]}"
    admin = create_engine(PG_URL, isolation_level="AUTOCOMMIT")
    engine = create_engine(PG_URL, connect_args={"options": f"-csearch_path={schema}"})
    try:
        with admin.connect() as setup:
            setup.execute(text(f"CREATE SCHEMA {schema}"))
        with engine.connect() as conn:
            for statement in _TABLES:
                conn.execute(text(statement))
            conn.commit()
            yield conn
    finally:
        engine.dispose()
        with admin.connect() as teardown:
            teardown.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))
        admin.dispose()


def _insert_pause(conn, conversation_id: str, items: list[dict]) -> None:
    conn.execute(text("INSERT INTO conversations (id) VALUES (:c)"), {"c": conversation_id})
    conn.execute(
        text(
            "INSERT INTO conversation_pending_tool_calls (conversation_id, history_index, items, payload) "
            "VALUES (:c, 2, CAST(:i AS jsonb), CAST('{}' AS jsonb))"
        ),
        {"c": conversation_id, "i": json.dumps(items)},
    )


def _pause(conn, conversation_id: str) -> dict:
    return dict(
        conn.execute(
            text("SELECT group_id, items, payload FROM conversation_pending_tool_calls WHERE conversation_id = :c"),
            {"c": conversation_id},
        )
        .mappings()
        .one()
    )


def test_upgrade_moves_clean_pauses_and_leaves_the_others_as_legacy_rows(connection, caplog) -> None:
    clean = [_call("t1", "search"), _call("t2", "write"), _call("t3", "read", auto_allowed=True)]
    no_thought = [_call("t1"), _call(None, "write")]
    shared_thought = [_call("t1"), _call("t1", "write")]
    _insert_pause(connection, "clean", clean)
    _insert_pause(connection, "no-thought", no_thought)
    _insert_pause(connection, "shared-thought", shared_thought)
    connection.commit()
    module = importlib.import_module(MODULE)
    caplog.set_level(logging.INFO, logger=module.__name__)

    with Operations.context(MigrationContext.configure(connection)):
        module.upgrade()
    connection.commit()

    moved = _pause(connection, "clean")
    assert moved["group_id"]
    assert moved["payload"]["pause_group"] == moved["group_id"]
    assert moved["payload"]["auto_items"] == [{"position": 2, "item": clean[2]}]
    assert moved["items"] == clean
    rows = connection.execute(
        text("SELECT group_id, subject_key, state FROM conversation_decisions ORDER BY subject_key")
    ).all()
    assert rows == [(moved["group_id"], "t1", "pending"), (moved["group_id"], "t2", "pending")]

    for conversation_id, items in (("no-thought", no_thought), ("shared-thought", shared_thought)):
        legacy = _pause(connection, conversation_id)
        assert legacy == {"group_id": None, "items": items, "payload": {}}, conversation_id

    assert "moved=1 skipped=2" in caplog.text


_WAITING_HISTORY = [
    {"role": "User", "message": "go"},
    {
        "role": "Assistant",
        "thoughts": [{"id": "t1", "interrupted": True, "children": [{"id": "c", "interrupted": True}]}],
    },
]


def _set_history(conn, conversation_id: str) -> None:
    conn.execute(
        text("UPDATE conversations SET history = CAST(:h AS jsonb) WHERE id = :c"),
        {"c": conversation_id, "h": json.dumps(_WAITING_HISTORY)},
    )


@pytest.mark.parametrize("payload_sql", ["'{}'", "'{\"pause_group\": \"another-group\"}'"])
def test_downgrade_keeps_a_pause_whose_marker_does_not_name_its_group(connection, payload_sql) -> None:
    _insert_pause(connection, "stale", [_call("t1"), _call("t2", "write")])
    _set_history(connection, "stale")
    connection.commit()
    module = importlib.import_module(MODULE)
    with Operations.context(MigrationContext.configure(connection)):
        module.upgrade()
        connection.execute(
            text(
                "UPDATE conversation_decisions SET state = 'approved' "
                "WHERE conversation_id = 'stale' AND subject_key = 't1'"
            )
        )
        connection.execute(
            text(f"UPDATE conversation_pending_tool_calls SET payload = CAST({payload_sql} AS jsonb)")  # noqa: S608  # fixed literals from the parametrization
        )
        module.downgrade()
    connection.commit()

    pauses = {row[0] for row in connection.execute(text("SELECT conversation_id FROM conversation_pending_tool_calls"))}
    assert pauses == {"stale"}
    untouched = connection.execute(text("SELECT history FROM conversations WHERE id = 'stale'")).scalar_one()
    assert untouched == _WAITING_HISTORY


def test_downgrade_ends_a_half_decided_pause_and_keeps_an_undecided_one(connection) -> None:
    _insert_pause(connection, "half", [_call("t1"), _call("t2", "write")])
    _insert_pause(connection, "open", [_call("t1")])
    _insert_pause(connection, "legacy", [_call("t1"), _call(None, "write")])
    for conversation_id in ("half", "open", "legacy"):
        _set_history(connection, conversation_id)
    connection.commit()
    module = importlib.import_module(MODULE)
    with Operations.context(MigrationContext.configure(connection)):
        module.upgrade()
        connection.execute(
            text(
                "UPDATE conversation_decisions SET state = 'approved' "
                "WHERE conversation_id = 'half' AND subject_key = 't1'"
            )
        )
        module.downgrade()
    connection.commit()

    pauses = {row[0] for row in connection.execute(text("SELECT conversation_id FROM conversation_pending_tool_calls"))}
    assert pauses == {"open", "legacy"}
    history = connection.execute(text("SELECT history FROM conversations WHERE id = 'half'")).scalar_one()
    step = history[1]["thoughts"][0]
    assert step["interrupted"] is False and step["aborted"] is True
    assert step["children"][0]["aborted"] is True
    untouched = connection.execute(text("SELECT history FROM conversations WHERE id = 'open'")).scalar_one()
    assert untouched == _WAITING_HISTORY
    columns = {
        row[0]
        for row in connection.execute(
            text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'conversation_pending_tool_calls'"
            )
        )
    }
    assert "group_id" not in columns
