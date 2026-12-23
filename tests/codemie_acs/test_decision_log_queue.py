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
from datetime import UTC, datetime, timedelta

from codemie_acs.repository.decision_log_event import DecisionLogEvent
from codemie_acs.service.decision_log_queue import DecisionLogQueue, Loss

BASE = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _at(seconds: int) -> datetime:
    return BASE + timedelta(seconds=seconds)


def _event(seconds: int, event_id: str | None = None) -> DecisionLogEvent:
    return DecisionLogEvent(event_id or f"event-{seconds}", "decision.made", _at(seconds), "decision")


def test_a_full_queue_refuses_an_event_and_tallies_the_drops_until_they_are_taken():
    queue = DecisionLogQueue(2)
    for seconds in (10, 11, 30, 5, 20):
        queue.put(_event(seconds))

    assert queue.size() == 2
    assert queue.take_drops() == Loss(_at(5), _at(30), 3)
    assert queue.take_drops() is None


def test_the_oldest_time_is_that_of_the_first_event_or_of_an_older_drop():
    queue = DecisionLogQueue(10)
    assert queue.oldest() is None
    for seconds in (10, 20, 30, 40):
        queue.put(_event(seconds))

    assert [event.event_id for event in queue.take(2)] == ["event-10", "event-20"]
    assert queue.oldest() == _at(30)

    queue.count_drop(_at(15))
    assert queue.oldest() == _at(15)

    queue.take(10)
    assert queue.oldest() == _at(15)

    queue.take_drops()
    assert queue.oldest() is None


def test_concurrent_puts_and_takes_lose_nothing():
    queue = DecisionLogQueue(100000)
    total = 4000
    taken: list[DecisionLogEvent] = []
    stop = threading.Event()

    def producer(offset: int) -> None:
        for index in range(total // 4):
            queue.put(_event(index, f"p{offset}-{index}"))

    def consumer() -> None:
        while not stop.is_set():
            taken.extend(queue.take(50))

    consumer_thread = threading.Thread(target=consumer)
    consumer_thread.start()
    producers = [threading.Thread(target=producer, args=(offset,)) for offset in range(4)]
    for thread in producers:
        thread.start()
    for thread in producers:
        thread.join(60)
    stop.set()
    consumer_thread.join(60)
    taken.extend(queue.take(total))

    assert len({event.event_id for event in taken}) == total
