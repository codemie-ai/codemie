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
from functools import partial

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from tests.codemie_acs.history_rows import REQUIRED_CONTEXT, SCHEMA, commit_outcome, events, set_context

WRITE_EVENT = text(f"SELECT {SCHEMA}.acs_write_event(:event_type, :row_key, CAST(:detail AS jsonb))")
COUNT_EVENTS = text(f"SELECT count(*) FROM {SCHEMA}.acs_history_event")
COUNT_STAGING = text(f"SELECT count(*) FROM {SCHEMA}.acs_history_staging")
CURRENT_XACT_ID = text("SELECT pg_current_xact_id()::text")
CLOCK = text("SELECT clock_timestamp()")
DETAIL = {"link_id": "link-1"}
UNIQUE_EVENT_TYPE = "share_link.invalidated"
UNIQUE_INDEX = "acs_history_event_share_link_row_key"


def _write_event(connection: Connection, event_type: str, row_key: str | None, detail: dict = DETAIL) -> None:
    connection.execute(WRITE_EVENT, {"event_type": event_type, "row_key": row_key, "detail": json.dumps(detail)})


def _staged_events(engine: Engine) -> int:
    with engine.connect() as connection:
        return connection.execute(COUNT_STAGING).scalar_one()


def test_written_event_appears_only_at_commit_without_table_or_images(sync_engine: Engine) -> None:
    with sync_engine.begin() as connection:
        set_context(connection, epoch=7, reason="reason-1", origin="origin-1")
        _write_event(connection, "share_link.invalidated", "link-1")
        xact_id = connection.execute(CURRENT_XACT_ID).scalar_one()
        before_commit = (connection.execute(COUNT_EVENTS).scalar_one(), connection.execute(COUNT_STAGING).scalar_one())
        clock_before_commit = connection.execute(CLOCK).scalar_one()

    [event] = events(sync_engine)
    assert before_commit == (0, 1)
    assert _staged_events(sync_engine) == 0
    assert (event.event_type, event.table_name, event.row_key, event.detail) == (
        "share_link.invalidated",
        None,
        "link-1",
        DETAIL,
    )
    assert (event.previous_image, event.new_image) == (None, None)
    assert {name: getattr(event, name) for name in REQUIRED_CONTEXT} == REQUIRED_CONTEXT
    assert (event.epoch, event.reason_id, event.origin) == (7, "reason-1", "origin-1")
    assert str(event.xact_id) == xact_id
    assert event.occurred_at >= clock_before_commit


def test_an_event_with_a_unique_row_key_is_written_once_also_without_context(sync_engine: Engine) -> None:
    with sync_engine.begin() as connection:
        _write_event(connection, UNIQUE_EVENT_TYPE, "key-1")

    second = partial(_write_event, event_type=UNIQUE_EVENT_TYPE, row_key="key-1", detail={"second": True})
    assert UNIQUE_INDEX in commit_outcome(sync_engine, second)
    without_key = partial(_write_event, event_type=UNIQUE_EVENT_TYPE, row_key=None)
    assert "without a row key" in commit_outcome(sync_engine, without_key)

    unregistered = partial(_write_event, event_type="grant.vanished", row_key="key-1")
    assert "grant.vanished" in commit_outcome(sync_engine, unregistered)

    assert [(event.event_type, event.row_key, event.detail, event.actor_id) for event in events(sync_engine)] == [
        (UNIQUE_EVENT_TYPE, "key-1", DETAIL, None)
    ]
    assert _staged_events(sync_engine) == 0
