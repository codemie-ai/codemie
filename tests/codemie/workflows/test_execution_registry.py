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

import threading

import pytest

from codemie.workflows.execution_registry import ExecutionRegistry, execution_registry


@pytest.fixture
def registry():
    reg = ExecutionRegistry()
    reg.set_enabled(True)
    return reg


def _hold_runs(registry, ids):
    """Start one thread per id that stays inside run() until released."""
    entered = threading.Barrier(len(ids) + 1)
    leave = threading.Event()

    def worker(execution_id):
        with registry.run(execution_id):
            entered.wait()
            leave.wait(5)

    threads = [threading.Thread(target=worker, args=(i,)) for i in ids]
    for t in threads:
        t.start()
    entered.wait(5)
    return leave, threads


def _stop(leave, threads):
    leave.set()
    for t in threads:
        t.join(5)


def test_module_singleton_disabled_by_default():
    assert isinstance(execution_registry, ExecutionRegistry)
    assert ExecutionRegistry().enabled is False


def test_run_counts_and_is_live(registry):
    with registry.run("e1"):
        assert registry.count() == 1
        assert registry.is_live("e1")
    assert registry.count() == 0
    assert not registry.is_live("e1")
    assert not registry.is_live("unknown")


def test_disabled_run_is_noop():
    reg = ExecutionRegistry()
    with reg.run("e1"):
        assert reg.count() == 0
        assert not reg.is_live("e1")


def test_nested_run_not_counted(registry):
    with registry.run("p"):
        with registry.run("c"):
            assert registry.count() == 1
            assert not registry.is_live("c")
            assert registry.is_live("p")
        assert registry.is_live("p")
    assert registry.count() == 0


def test_duplicate_id_counts_twice(registry):
    entered = threading.Barrier(3)
    first_leave = threading.Event()
    second_leave = threading.Event()
    first_done = threading.Event()

    def worker(leave, done=None):
        with registry.run("e1"):
            entered.wait()
            leave.wait(5)
        if done:
            done.set()

    t1 = threading.Thread(target=worker, args=(first_leave, first_done))
    t2 = threading.Thread(target=worker, args=(second_leave,))
    t1.start()
    t2.start()
    entered.wait(5)
    assert registry.count() == 2

    first_leave.set()
    first_done.wait(5)
    assert registry.count() == 1
    assert registry.is_live("e1")

    second_leave.set()
    t1.join(5)
    t2.join(5)
    assert registry.count() == 0
    assert not registry.is_live("e1")


def test_exit_on_exception_removes_entry_and_marker(registry):
    with pytest.raises(RuntimeError):
        with registry.run("e1"):
            raise RuntimeError("boom")
    assert registry.count() == 0
    with registry.run("e2"):
        assert registry.count() == 1
        assert registry.is_live("e2")


def test_concurrent_50_runs(registry):
    start = threading.Barrier(51)
    stop_sampling = threading.Event()
    samples = []

    def worker(i):
        start.wait()
        with registry.run(f"e{i}"):
            pass

    def sampler():
        while not stop_sampling.is_set():
            samples.append(registry.count())

    sampling = threading.Thread(target=sampler)
    sampling.start()
    workers = [threading.Thread(target=worker, args=(i,)) for i in range(50)]
    for t in workers:
        t.start()
    start.wait(5)
    for t in workers:
        t.join(5)
    stop_sampling.set()
    sampling.join(5)

    assert samples
    assert all(0 <= s <= 50 for s in samples)
    assert registry.count() == 0


def test_has_capacity_strict(registry):
    leave, threads = _hold_runs(registry, [f"e{i}" for i in range(4)])
    try:
        assert registry.count() == 4
        assert registry.has_capacity(5)
    finally:
        _stop(leave, threads)

    leave, threads = _hold_runs(registry, [f"e{i}" for i in range(5)])
    try:
        assert registry.count() == 5
        assert not registry.has_capacity(5)
    finally:
        _stop(leave, threads)


def test_reserve_slot_is_idempotent_for_a_held_id(registry):
    assert registry.reserve_slot("x", 5) is True
    assert registry.count() == 1
    assert not registry.is_live("x")

    # Duplicate while pending: no second slot.
    assert registry.reserve_slot("x", 5) is True
    assert registry.count() == 1

    # Duplicate while running: no second slot.
    with registry.run("x"):
        assert registry.count() == 1
        assert registry.is_live("x")
        assert registry.reserve_slot("x", 5) is True
        assert registry.count() == 1
    assert registry.count() == 0


def test_reserve_slot_refused_at_limit(registry):
    leave, threads = _hold_runs(registry, [f"e{i}" for i in range(5)])
    try:
        assert registry.reserve_slot("x", 5) is False
        assert registry.count() == 5
    finally:
        _stop(leave, threads)


def test_release_slot_drops_pending_and_is_idempotent(registry):
    registry.release_slot("unknown")
    assert registry.count() == 0

    assert registry.reserve_slot("y", 5)
    assert registry.count() == 1
    registry.release_slot("y")
    assert registry.count() == 0
    registry.release_slot("y")
    assert registry.count() == 0


def test_release_slot_after_run_converted_reservation_is_noop(registry):
    assert registry.reserve_slot("x", 5)
    with registry.run("x"):
        registry.release_slot("x")
        assert registry.count() == 1
        assert registry.is_live("x")
    assert registry.count() == 0
    registry.release_slot("x")
    assert registry.count() == 0


def test_reserve_slot_works_when_disabled():
    reg = ExecutionRegistry()
    assert reg.reserve_slot("x", 5) is True
    assert reg.count() == 1
    reg.release_slot("x")
    assert reg.count() == 0


def test_reserve_slot_race_one_winner(registry):
    leave, threads = _hold_runs(registry, [f"e{i}" for i in range(4)])
    try:
        barrier = threading.Barrier(2)
        results = {}

        def reserver(execution_id):
            barrier.wait()
            results[execution_id] = registry.reserve_slot(execution_id, 5)

        racers = [threading.Thread(target=reserver, args=(i,)) for i in ("a", "b")]
        for t in racers:
            t.start()
        for t in racers:
            t.join(5)

        winners = [i for i, ok in results.items() if ok]
        assert len(winners) == 1
        assert registry.count() == 5
        registry.release_slot(winners[0])
    finally:
        _stop(leave, threads)
    assert registry.count() == 0


# --- A claimed run that waits for its thread is live (the lease must be kept) ---


def test_starting_run_is_live_but_takes_no_slot(registry):
    registry.mark_starting("e1")

    assert registry.is_live("e1")
    assert registry.count() == 0


def test_starting_run_becomes_a_normal_run_when_it_starts(registry):
    registry.mark_starting("e1")

    with registry.run("e1"):
        assert registry.count() == 1
        assert registry.is_live("e1")
    assert not registry.is_live("e1"), "the marker is gone with the run"


def test_cleared_starting_run_is_not_live(registry):
    registry.mark_starting("e1")
    registry.clear_starting("e1")
    registry.clear_starting("unknown")

    assert not registry.is_live("e1")


def test_starting_marker_is_ignored_when_counting_is_disabled():
    reg = ExecutionRegistry()
    reg.mark_starting("e1")

    assert not reg.is_live("e1")


def test_starting_marker_expires_so_a_thread_that_never_starts_cannot_hold_the_lease(registry):
    from unittest.mock import patch

    from codemie.workflows import execution_registry as module

    with patch.object(module.time, "monotonic", return_value=1000.0):
        registry.mark_starting("e1")
    with patch.object(module.time, "monotonic", return_value=1000.0 + module.STARTING_MAX_AGE_SECONDS + 1):
        assert not registry.is_live("e1")
