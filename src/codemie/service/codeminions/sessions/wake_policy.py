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

"""Leaf-level wake/replace policy for CodeMinions sessions.

Replaces threading ``allow_wake_or_replace: bool`` through ~27 call signatures.
When CodeMinions is disabled OR inside ``cleanup_only_scope()``, wake and sandbox
replacement operations are suppressed at the leaf decision points so cleanup never
launches or wakes a replacement sandbox.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from codemie.service.codeminions import feature

_CLEANUP_ONLY: ContextVar[bool] = ContextVar("codeminions_cleanup_only", default=False)


def is_cleanup_only() -> bool:
    """Whether the current execution context is explicitly restricted to cleanup-only operations."""
    return _CLEANUP_ONLY.get()


def allow_wake_or_replace() -> bool:
    """Whether waking a suspended sandbox or replacing a lost actor is currently permitted."""
    if _CLEANUP_ONLY.get():
        return False
    return feature.codeminions_enabled()


@contextmanager
def cleanup_only_scope() -> Iterator[None]:
    """Suppress wake/replace operations for the duration of the block (propagates across tasks)."""
    token = _CLEANUP_ONLY.set(True)
    try:
        yield
    finally:
        _CLEANUP_ONLY.reset(token)
