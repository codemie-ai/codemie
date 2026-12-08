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
from collections.abc import Callable, Collection

from codemie.configs import logger
from codemie.core.thread import CancellationReason, ThreadedGenerator


class GenerationManager:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if not cls._instance:
            with cls._lock:
                if not cls._instance:
                    cls._instance = super().__new__(cls, *args, **kwargs)
                    cls._instance._generators = {}
                    cls._instance._on_end = {}
                    cls._instance._on_register = {}
                    cls._instance._reg_lock = threading.Lock()
        return cls._instance

    def register(self, conversation_id: str, generator: ThreadedGenerator) -> None:
        if not conversation_id:
            return
        with self._reg_lock:
            if conversation_id not in self._generators:
                self._generators[conversation_id] = set()
            self._generators[conversation_id].add(generator)
            callbacks = self._on_register.pop(generator.request_uuid, [])
            logger.debug(
                f"Registered generator for conversation_id={conversation_id}. "
                f"Total registered: {len(self._generators[conversation_id])}"
            )
        for callback in callbacks:
            try:
                callback(generator)
            except Exception:
                logger.exception(f"on_register callback failed for request_id={generator.request_uuid}")

    def on_register(self, request_id: str, callback: Callable[[ThreadedGenerator], None]) -> None:
        """Run ``callback(generator)`` once when the generator of ``request_id`` registers."""
        with self._reg_lock:
            self._on_register.setdefault(request_id, []).append(callback)

    def on_end(self, request_id: str, callback: Callable[[], None]) -> None:
        """Run ``callback`` once when the generator of ``request_id`` is unregistered (``abort`` keeps it)."""
        with self._reg_lock:
            self._on_end.setdefault(request_id, []).append(callback)

    def drop_on_end(self, request_id: str) -> None:
        with self._reg_lock:
            self._on_end.pop(request_id, None)
            self._on_register.pop(request_id, None)

    def unregister(self, conversation_id: str, generator: ThreadedGenerator) -> None:
        with self._reg_lock:
            callbacks = self._on_end.pop(generator.request_uuid, [])
            if conversation_id and conversation_id in self._generators:
                self._generators[conversation_id].discard(generator)
                if not self._generators[conversation_id]:
                    del self._generators[conversation_id]
                logger.debug(f"Unregistered generator for conversation_id={conversation_id}")
        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.exception(f"on_end callback failed for request_id={generator.request_uuid}")

    def abort(self, conversation_id: str, request_id: str | None = None, skip: Collection[str] = ()) -> bool:
        """Close the conversation's generators on this pod: every one, or with ``request_id`` only that request's
        (a server-side turn stops its own generation, never a turn started after it); generators of a request in
        ``skip`` are left running (the server-side turns, which stop through their own flag)."""
        if not conversation_id:
            return False
        aborted = False
        with self._reg_lock:
            if conversation_id in self._generators:
                generators = self._generators[conversation_id]
                chosen = [
                    gen
                    for gen in generators
                    if (request_id is None or gen.request_uuid == request_id) and gen.request_uuid not in skip
                ]
                for gen in chosen:
                    if not gen.is_closed():
                        gen.close(reason=CancellationReason.ABORTED_BY_USER)
                        aborted = True
                    generators.discard(gen)
                if not generators:
                    del self._generators[conversation_id]
                logger.debug(f"Aborted generators for conversation_id={conversation_id}")
        return aborted

    def has_request(self, conversation_id: str, request_id: str) -> bool:
        """Whether a generator of ``request_id`` is registered for the conversation on this pod."""
        with self._reg_lock:
            return any(gen.request_uuid == request_id for gen in self._generators.get(conversation_id, ()))

    def by_request(self, conversation_id: str, request_id: str) -> ThreadedGenerator | None:
        """The generator of ``request_id`` registered for the conversation on this pod, or ``None``."""
        with self._reg_lock:
            for gen in self._generators.get(conversation_id, ()):
                if gen.request_uuid == request_id:
                    return gen
        return None

    def is_active(self, conversation_id: str) -> bool:
        if not conversation_id:
            return False
        with self._reg_lock:
            if conversation_id in self._generators:
                return any(not gen.is_closed() for gen in self._generators[conversation_id])
        return False

    def get_generator(self, conversation_id: str) -> ThreadedGenerator | None:
        """Get the active generator for a conversation if one exists."""
        if not conversation_id:
            return None
        with self._reg_lock:
            if conversation_id in self._generators:
                for gen in self._generators[conversation_id]:
                    if not gen.is_closed():
                        return gen
                if self._generators[conversation_id]:
                    return next(iter(self._generators[conversation_id]))
        return None
