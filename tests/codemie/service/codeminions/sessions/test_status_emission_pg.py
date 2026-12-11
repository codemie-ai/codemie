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

"""The status emission cases re-run on PostgreSQL, plus the lock order check (AC6): a user message holding the event
counter and a state transition holding the session row both complete. Needs an isolated PostgreSQL database."""

from __future__ import annotations

import os
import threading
import time

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

from codemie.rest_api.models.codeminions import SessionState
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel
from codemie.service.codeminions.sessions.events import record_user_input_in
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.service.codeminions.sessions import test_status_emission as cases

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)

WAIT_S = 20
OVERLAP_S = 0.5  # long enough for the transition to take the session row and queue on the counter


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"], pool_size=10)
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_status_emission_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


events = cases.events
repo = cases.repo
created = cases.created

test_transition_emits_one_status_per_real_change = cases.test_transition_emits_one_status_per_real_change
test_a_retried_pass_on_the_same_version_emits_once = cases.test_a_retried_pass_on_the_same_version_emits_once
test_end_step_emits_on_change_and_not_when_it_keeps_the_state = (
    cases.test_end_step_emits_on_change_and_not_when_it_keeps_the_state
)
test_stop_suspended_emits_stopping_once = cases.test_stop_suspended_emits_stopping_once
test_a_recorder_failure_rolls_the_write_back = cases.test_a_recorder_failure_rolls_the_write_back


def test_user_message_concurrent_with_a_transition_both_complete(engine, repo, created):
    work = cases.to_work(repo, created)
    router = FakeRouter()
    host = OutboxHostChannel(router.client(), router.address_of, engine=engine)
    counter_held = threading.Event()
    transition_started = threading.Event()
    results: dict[str, object] = {}

    def user_message() -> None:
        try:
            with Session(engine) as db:
                record_user_input_in(
                    db,
                    host,
                    work.id,
                    ("user.message", {"text": "hi"}),
                    ("session.message", {"content": [{"type": "text", "text": "hi"}], "options": {}}),
                )
                counter_held.set()  # the counter row is locked until this commit
                transition_started.wait(WAIT_S)
                time.sleep(OVERLAP_S)
                db.commit()
            results["message"] = True
        except Exception as error:  # noqa: BLE001  # reported by the assertion below
            results["message"] = error

    def transition() -> None:
        counter_held.wait(WAIT_S)
        transition_started.set()
        try:
            results["transition"] = repo.transition(work.id, work.version, [SessionState.WORK], SessionState.SUSPENDING)
        except Exception as error:  # noqa: BLE001  # reported by the assertion below
            results["transition"] = error

    threads = [threading.Thread(target=user_message), threading.Thread(target=transition)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_S * 2)

    assert results == {"message": True, "transition": True}
    assert repo.get(work.id).state == SessionState.SUSPENDING
    assert cases.statuses(engine, work.id) == [{"status": "working"}, {"status": "falling_asleep"}]
