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

"""Hooks run after conversations are deleted.

Other modules register a handler with ``on_deleted`` (a product bridge does it from its own registration module, so
this module never imports it). The delete routes pass the ids they removed to ``notify_deleted`` through FastAPI
``BackgroundTasks``: every handler runs after the response, and a failing one is logged by error type and never stops
the next.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Collection

from codemie.configs.logger import logger

DeletedHandler = Callable[[list[str]], Awaitable[None] | None]

_handlers: list[DeletedHandler] = []


def on_deleted(fn: DeletedHandler) -> DeletedHandler:
    """Register ``fn`` to receive the ids of deleted conversations; registering it again is a no-op."""
    if fn not in _handlers:
        _handlers.append(fn)
    return fn


async def notify_deleted(conversation_ids: Collection[str]) -> None:
    """Run every handler with ``conversation_ids``; nothing runs for an empty list and no handler error escapes."""
    ids = list(conversation_ids)
    if not ids:
        return
    for handler in _handlers:
        try:
            result = handler(ids)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 - a handler never breaks the delete or the other handlers
            name = getattr(handler, "__name__", type(handler).__name__)
            logger.warning(f"Conversation delete hook {name} failed: {type(exc).__name__}")
