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
from collections import deque
from dataclasses import dataclass
from datetime import datetime

from codemie_acs.repository.decision_log_event import DecisionLogEvent


@dataclass(frozen=True)
class Loss:
    starts_at: datetime
    ends_at: datetime
    count: int

    def joined_with(self, other: Loss | None) -> Loss:
        if other is None:
            return self
        return Loss(min(self.starts_at, other.starts_at), max(self.ends_at, other.ends_at), self.count + other.count)


class DecisionLogQueue:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._events: deque[DecisionLogEvent] = deque()
        self._drops: Loss | None = None

    def put(self, event: DecisionLogEvent) -> None:
        with self._lock:
            if len(self._events) < self._limit:
                self._events.append(event)
            else:
                self._add_drop(event.occurred_at)

    def count_drop(self, occurred_at: datetime) -> None:
        with self._lock:
            self._add_drop(occurred_at)

    def take(self, limit: int) -> list[DecisionLogEvent]:
        with self._lock:
            return [self._events.popleft() for _ in range(min(limit, len(self._events)))]

    def take_drops(self) -> Loss | None:
        with self._lock:
            drops, self._drops = self._drops, None
            return drops

    def size(self) -> int:
        with self._lock:
            return len(self._events)

    def oldest(self) -> datetime | None:
        with self._lock:
            times = [self._events[0].occurred_at] if self._events else []
            if self._drops is not None:
                times.append(self._drops.starts_at)
            return min(times, default=None)

    def _add_drop(self, occurred_at: datetime) -> None:
        self._drops = Loss(occurred_at, occurred_at, 1).joined_with(self._drops)
