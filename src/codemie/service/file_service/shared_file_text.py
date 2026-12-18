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

from __future__ import annotations

import threading
from collections.abc import Callable


class SharedFileText:
    """Request-scoped converted text, one str per (owner, file name).

    Subagent children of one request share a holder, so a file is converted or decoded once.
    Each key has its own lock: a slow file never blocks another file. A failed conversion's placeholder is
    kept for the request too, so the children do not repeat a failed conversion.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[tuple[str, str], threading.Lock] = {}
        self._texts: dict[tuple[str, str], str] = {}

    def get_or_compute(self, key: tuple[str, str], compute: Callable[[], str]) -> str:
        """Return the stored text of key; else call compute() and store its text."""
        with self._guard:
            key_lock = self._locks.setdefault(key, threading.Lock())
        with key_lock:
            if key in self._texts:
                return self._texts[key]
            text = compute()
            self._texts[key] = text
            return text
