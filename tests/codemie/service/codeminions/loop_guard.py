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

"""The loop guard (AC8): records blocking DB checkouts and token sealing/opening made on the event loop by a
CodeMinions coroutine. The autouse ``loop_guard`` fixture in ``conftest.py`` runs every CodeMinions test under it."""

from __future__ import annotations

import asyncio
import inspect
import sys
import traceback
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from sqlalchemy import event
from sqlalchemy.pool import Pool

from codemie.service.codeminions.channel import tokens

_REPO_ROOT = Path(__file__).resolve().parents[4]
SVC_ROOT = str(_REPO_ROOT / "src" / "codemie" / "service" / "codeminions") + "/"
"""Where the AR-8 rule applies: coroutines defined under this directory must not block the loop."""
TESTS_ROOT = str(_REPO_ROOT / "tests") + "/"

_ASYNC_FLAGS = inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR


@dataclass(frozen=True)
class LoopHit:
    what: str
    stack: str


@dataclass
class LoopGuard:
    """What a CodeMinions coroutine ran blocking on the event loop. Recorded, not raised: the watched paths log and
    swallow errors.

    Only calls made under a coroutine (or async generator) defined in ``roots`` count: AR-8 governs the service's
    coroutines, directly or through a sync helper they call. The innermost coroutine on the stack decides; a test's
    own coroutine (its body's data setup, or an async test double such as a fake port that reads the DB to assert
    ordering) ends the search unrecorded, while another production coroutine passes it on to its caller.
    """

    roots: tuple[str, ...] = (SVC_ROOT,)
    hits: list[LoopHit] = field(default_factory=list)

    def record(self, what: str) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return  # a worker thread (``asyncio.to_thread``) or plain sync code: fine
        if not self._under_a_watched_coroutine():
            return
        self.hits.append(LoopHit(what, _trimmed_stack()))

    def _under_a_watched_coroutine(self) -> bool:
        frame = sys._getframe(2)  # skip this method and record
        while frame is not None:
            code = frame.f_code
            if code.co_flags & _ASYNC_FLAGS:
                if code.co_filename.startswith(self.roots):
                    return True
                if code.co_filename.startswith(TESTS_ROOT):
                    return False
            frame = frame.f_back
        return False

    def assert_clean(self) -> None:
        if self.hits:
            listed = "\n\n".join(f"[{n}] {hit.what}\n{hit.stack}" for n, hit in enumerate(self.hits, 1))
            pytest.fail(
                f"{len(self.hits)} blocking call(s) ran on the event loop; offload them with asyncio.to_thread "
                f"(or the owner's executor):\n\n{listed}",
                pytrace=False,
            )


def _trimmed_stack() -> str:
    """The ``src/codemie`` frames of the current stack; the innermost test frames when none are there."""
    frames = traceback.extract_stack()[:-2]  # drop _trimmed_stack and LoopGuard.record
    kept = [f for f in frames if "/src/codemie/" in f.filename]
    if not kept:
        kept = [f for f in frames if "/tests/" in f.filename and not f.filename.endswith(__file__)][-3:]
    return "".join(traceback.format_list(kept)).rstrip()


@contextmanager
def watch_loop(roots: tuple[str, ...] = (SVC_ROOT,)) -> Iterator[LoopGuard]:
    """Watch every pool checkout (all engines: one ``Pool`` class listener) and ``tokens.seal``/``open_token`` at entry.

    The tokens are patched on the module attribute: every caller looks them up as ``tokens.seal`` / ``tokens.open_token``.
    """
    guard = LoopGuard(roots=roots)
    seal, open_token = tokens.seal, tokens.open_token

    def on_checkout(_dbapi_connection, _record, _proxy) -> None:
        guard.record("pool checkout")

    def watched_seal(token: str) -> str:
        guard.record("tokens.seal")
        return seal(token)

    def watched_open_token(token_enc: str) -> str:
        guard.record("tokens.open_token")
        return open_token(token_enc)

    event.listen(Pool, "checkout", on_checkout)
    tokens.seal, tokens.open_token = watched_seal, watched_open_token
    try:
        yield guard
    finally:
        tokens.seal, tokens.open_token = seal, open_token
        event.remove(Pool, "checkout", on_checkout)
