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

"""In-memory, per-process registry of the root workflow runs of this process.

The workflow engine counts each root run; the workflow recovery port reads the count and the live ids.
Memory only: no I/O, no expiry. Nested runs (sub-workflow children) are not counted.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(eq=False)
class RunHandle:
    """One counted root run. Compared by identity, so two runs of one id are two entries."""

    execution_id: str


# Set while a root run is active in this context; a nested run sees it and is not counted.
_current_run: ContextVar[RunHandle | None] = ContextVar("codemie_current_workflow_run", default=None)


#: A claimed run that has not started its thread by then is no longer held live. Its lease then lapses and the
#: detector may take it over. Longer than any normal wait for the thread pool.
STARTING_MAX_AGE_SECONDS: float = 600.0


class ExecutionRegistry:
    """Counts root workflow runs and pending reservations of this process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._enabled = False
        self._runs: dict[RunHandle, str] = {}
        self._pending: set[str] = set()
        # Runs claimed by this pod whose thread has not started: live for the lease, not counted against the limit.
        self._starting: dict[str, float] = {}

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled

    @property
    def enabled(self) -> bool:
        return self._enabled

    @contextmanager
    def run(self, execution_id: str) -> Iterator[None]:
        """Count one root run for its whole body. No-op when disabled or nested in another run."""
        if not self._enabled or _current_run.get() is not None:
            yield
            return

        handle = RunHandle(execution_id)
        with self._lock:
            # A pending reservation for this id becomes the run's entry: the count does not change.
            self._pending.discard(execution_id)
            self._starting.pop(execution_id, None)
            self._runs[handle] = execution_id
        token = _current_run.set(handle)
        try:
            yield
        finally:
            # Two separate steps, so that one failure cannot skip the other.
            try:
                with self._lock:
                    self._runs.pop(handle, None)
            finally:
                _current_run.reset(token)

    def _has_room(self, limit: int) -> bool:
        """Caller holds the lock."""
        return len(self._runs) + len(self._pending) < limit

    def _holds_slot(self, execution_id: str) -> bool:
        """Caller holds the lock."""
        return execution_id in self._pending or execution_id in self._runs.values()

    def reserve_slot(self, execution_id: str, limit: int) -> bool:
        """Hold one slot for a run that starts later. Return False when the count is at the limit.

        Idempotent: an id that already holds a slot (pending or running) takes no second one.
        The caller must call ``release_slot`` in a ``finally``: a reservation never expires.
        Works whether or not run counting is enabled.
        """
        with self._lock:
            if self._holds_slot(execution_id):
                return True
            if not self._has_room(limit):
                return False
            self._pending.add(execution_id)
            return True

    def release_slot(self, execution_id: str) -> None:
        """Drop a pending reservation. A no-op for an unknown id, a repeat call, or once a run
        converted the reservation (the run's own exit frees that slot)."""
        with self._lock:
            self._pending.discard(execution_id)

    def mark_starting(self, execution_id: str) -> None:
        """Hold the id live from the claim until its run starts, so the lease is kept while the thread waits.

        A no-op when counting is disabled. Call `clear_starting` when the run will not start; `run()` clears it
        itself. An entry older than `STARTING_MAX_AGE_SECONDS` is ignored, so a thread that never starts cannot
        keep the lease forever.
        """
        if not self._enabled:
            return
        with self._lock:
            self._starting[execution_id] = time.monotonic()

    def clear_starting(self, execution_id: str) -> None:
        with self._lock:
            self._starting.pop(execution_id, None)

    def _is_starting(self, execution_id: str) -> bool:
        """Caller holds the lock."""
        since = self._starting.get(execution_id)
        if since is None:
            return False
        if time.monotonic() - since > STARTING_MAX_AGE_SECONDS:
            del self._starting[execution_id]
            return False
        return True

    def count(self) -> int:
        with self._lock:
            return len(self._runs) + len(self._pending)

    def is_live(self, execution_id: str) -> bool:
        """True while at least one run of the id is active, or a claimed run waits for its thread to start.

        A slot reservation alone is not live.
        """
        with self._lock:
            return execution_id in self._runs.values() or self._is_starting(execution_id)

    def has_capacity(self, limit: int) -> bool:
        """True when the count is strictly below the limit."""
        with self._lock:
            return self._has_room(limit)


execution_registry = ExecutionRegistry()
