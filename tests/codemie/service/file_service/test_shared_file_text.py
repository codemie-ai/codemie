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

import threading

import pytest

from codemie.service.file_service.shared_file_text import SharedFileText


def _run_threads(count, target):
    barrier = threading.Barrier(count)
    results = [None] * count
    errors = []

    def worker(index):
        barrier.wait()
        try:
            results[index] = target()
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    return results, errors


class TestSharedFileText:
    def test_same_key_computes_once_across_threads(self):
        holder = SharedFileText()
        calls = []

        def compute():
            calls.append(1)
            return "text"

        results, errors = _run_threads(4, lambda: holder.get_or_compute(("u", "a.txt"), compute))

        assert errors == []
        assert results == ["text"] * 4
        assert len(calls) == 1

    def test_same_name_with_two_owners_keeps_two_entries(self):
        holder = SharedFileText()

        first = holder.get_or_compute(("u1", "a.txt"), lambda: "one")
        second = holder.get_or_compute(("u2", "a.txt"), lambda: "two")

        assert (first, second) == ("one", "two")
        assert holder.get_or_compute(("u1", "a.txt"), lambda: "x") == "one"
        assert holder.get_or_compute(("u2", "a.txt"), lambda: "x") == "two"

    def test_placeholder_is_kept_so_later_callers_do_not_recompute(self):
        holder = SharedFileText()
        calls = []

        def failing():
            calls.append(1)
            return "[Conversion failed]"

        results = [holder.get_or_compute(("u", "a"), failing) for _ in range(5)]

        assert results == ["[Conversion failed]"] * 5
        assert len(calls) == 1

    def test_compute_raising_releases_the_lock(self):
        holder = SharedFileText()

        def boom():
            raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            holder.get_or_compute(("u", "a"), boom)

        results, errors = _run_threads(2, lambda: holder.get_or_compute(("u", "a"), lambda: "ok"))
        assert errors == []
        assert results == ["ok", "ok"]

    def test_slow_key_does_not_block_another_key(self):
        holder = SharedFileText()
        entered = threading.Event()
        release = threading.Event()

        def slow():
            entered.set()
            assert release.wait(timeout=10)
            return "slow"

        slow_result = []
        t = threading.Thread(target=lambda: slow_result.append(holder.get_or_compute(("u", "slow"), slow)))
        t.start()
        assert entered.wait(timeout=10)

        # Would deadlock (and fail the join below) if one key held a lock shared with other keys.
        assert holder.get_or_compute(("u", "fast"), lambda: "fast") == "fast"

        release.set()
        t.join(timeout=10)
        assert slow_result == ["slow"]
