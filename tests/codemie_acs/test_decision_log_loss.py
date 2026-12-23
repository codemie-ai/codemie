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

import threading
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import Engine

from codemie.rest_api.main import app
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie_acs.repository import decision_log_store
from codemie_acs.service import decision_log_writer, facade
from codemie_acs.service.background_jobs import SESSION_STALENESS, gap_job
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import Target
from codemie_acs.service.decision_log_pipeline import pipeline
from codemie_acs.service.decision_log_queue import DecisionLogQueue
from codemie_acs.service.decision_log_writer import DecisionLogWriter
from codemie_acs.service.mode import AcsMode
from tests.codemie_acs.acs_rows import write_acs_rows, write_admin_assignments, write_member_assignments
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.conftest import seed_shipped_registry
from tests.codemie_acs.evidence_rows import (
    POLL_LIMIT_SECONDS,
    age_the_sessions,
    allow_gap_rows,
    decision_event,
    delegated_use_event,
    gap_rows,
    refuse_all_inserts,
    refuse_gap_rows,
    scalar,
    utc_now,
    wait_until,
)
from tests.codemie_acs.login import as_user
from tests.codemie_acs.seed import ALPHA, Seeded, seed

SITE = "/v1/decision-log-loss"
DECISIONS = 20


@pytest.fixture
def seeded(sync_engine: Engine) -> Seeded:
    seed_shipped_registry()
    seeded = seed(sync_engine)
    written = write_acs_rows(sync_engine, seeded)
    write_admin_assignments(sync_engine, seeded, written[ALPHA])
    write_member_assignments(sync_engine, seeded)
    set_mode(sync_engine, AcsMode.ENFORCE)
    return seeded


def _decide(seeded: Seeded, owner: User, count: int) -> int:
    for _ in range(count):
        decision = facade.check(
            make_context(owner, "corr"),
            "assistant.read",
            Target("assistant", seeded.assistant_id("P")),
            SITE,
            model=Assistant,
        )
        assert decision.allowed is True
    return count


def _decided_without_waiting(seeded: Seeded, owner: User) -> bool:
    decided: list[int] = []
    deciding = threading.Thread(target=lambda: decided.append(_decide(seeded, owner, DECISIONS)), daemon=True)
    deciding.start()
    deciding.join(POLL_LIMIT_SECONDS)
    return decided == [DECISIONS]


def test_decisions_do_not_wait_for_a_blocked_writer_or_for_space_in_a_full_queue(
    seeded, owner, partitioned, blocked_partition, monkeypatch
):
    monkeypatch.setattr(decision_log_writer, "FLUSH_INTERVAL_SECONDS", 0.02)
    writer_queue = pipeline.queue
    writer = DecisionLogWriter(writer_queue, partitioned)
    blocked_partition.lock()
    writer_queue.put(decision_event("held", utc_now()))
    writer.start()
    wait_until(lambda: writer_queue.size() == 0)

    assert _decided_without_waiting(seeded, owner), "blocked writer"
    assert writer_queue.size() == DECISIONS

    monkeypatch.setattr(pipeline, "queue", DecisionLogQueue(1))
    pipeline.queue.put(decision_event("filler", utc_now()))

    assert _decided_without_waiting(seeded, owner), "full queue"
    drops = pipeline.queue.take_drops()
    assert drops is not None
    assert drops.count == DECISIONS

    blocked_partition.release()
    writer.stop()
    assert len(_stored_ids(partitioned)) == 1 + DECISIONS


def test_a_request_with_a_nul_character_stores_its_error_event_and_the_other_events_of_the_batch(
    seeded, owner, partitioned
):
    writer = DecisionLogWriter(pipeline.queue, partitioned)
    object_id = seeded.assistant_id("P")

    _decide(seeded, owner, 1)
    with as_user(owner):
        response = TestClient(app).get(f"/v1/assistants/id/{object_id}%00")
    _decide(seeded, owner, 1)

    assert response.status_code == 500
    assert writer.run_pass()
    with partitioned.connect() as connection:
        stored = connection.execute(
            text(
                "SELECT event_type, object_type, native_verdict, object_id, project_key IS NOT NULL, "
                "snapshot IS NOT NULL, xact_id IS NULL FROM acs_decision_event ORDER BY occurred_at"
            )
        ).all()
    allowed = ("decision.made", "assistant", "allow", object_id, True, True, True)
    assert [tuple(row) for row in stored] == [
        allowed,
        ("decision.made", "assistant", "error", f"{object_id}\ufffd", False, False, True),
        allowed,
    ]


def _stored_ids(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return set(connection.execute(text("SELECT event_id FROM acs_decision_event")).scalars())


def test_an_inserted_batch_that_is_inserted_again_adds_no_row(partitioned: Engine) -> None:
    at = utc_now()
    produced = [decision_event("d-1", at), decision_event("d-2", at), delegated_use_event("u-1", at)]
    for _ in range(2):
        with partitioned.begin() as connection:
            decision_log_store.insert_events(connection, produced)

    assert _stored_ids(partitioned) == {"d-1", "d-2"}
    assert scalar(partitioned, "SELECT count(*) FROM acs_delegated_use_event") == 1


SILENCE = SESSION_STALENESS * 2


def _window_of_the_killed_writer(engine: Engine) -> tuple[datetime, datetime]:
    age_the_sessions(engine, SILENCE)
    gap_job(engine)
    [row] = gap_rows(engine)
    assert row.missed_count is None
    return row.window_starts_at + SILENCE, row.window_ends_at + SILENCE


def test_the_window_of_a_killed_writer_holds_each_event_that_it_did_not_store(
    partitioned: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decision_log_writer, "BATCH_SIZE", 2)
    queue = pipeline.queue
    writer = DecisionLogWriter(queue, partitioned)
    base = utc_now() - timedelta(seconds=30)
    produced = [decision_event(f"d-{index}", base + timedelta(seconds=index)) for index in range(5)]
    for event in produced:
        queue.put(event)
    assert writer.run_pass()
    slow_decision = decision_event("slow", utc_now() - timedelta(seconds=50))
    after_the_last_pass = decision_event("after", utc_now() + SESSION_STALENESS + timedelta(seconds=60))
    for event in (slow_decision, after_the_last_pass):
        queue.put(event)

    starts_at, ends_at = _window_of_the_killed_writer(partitioned)

    assert _stored_ids(partitioned) == {"d-0", "d-1"}
    for event in (*produced[2:], slow_decision, after_the_last_pass):
        assert starts_at <= event.occurred_at <= ends_at, event.event_id


def test_the_window_of_a_killed_writer_holds_a_loss_whose_gap_row_was_refused(partitioned: Engine) -> None:
    writer = DecisionLogWriter(pipeline.queue, partitioned)
    lost = decision_event("lost", utc_now() - timedelta(seconds=30))
    refuse_all_inserts(partitioned, lost.occurred_at)
    refuse_gap_rows(partitioned)
    pipeline.queue.put(lost)
    assert writer.run_pass()
    assert not writer.run_pass()
    assert gap_rows(partitioned) == []
    allow_gap_rows(partitioned)

    starts_at, ends_at = _window_of_the_killed_writer(partitioned)

    assert starts_at <= lost.occurred_at <= ends_at
