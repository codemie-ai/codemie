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

"""Pools and threads whose workers run in a copy of the caller's context, without its database session.

`keep_time=True` shares the caller's ACS mode and epoch with the worker: use it only when each caller waits for its
task. Use `keep_time=False` when a task can outlive its caller.
"""

from __future__ import annotations

import contextvars
import functools
import threading
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from codemie.clients.postgres import clear_ambient_session
from codemie_acs.context_api import enter_worker_context

__all__ = ["ContextExecutor", "ContextThread", "ContextTimer"]


def _worker_entry[T](fn: Callable[..., T], *, keep_time: bool) -> Callable[..., T]:
    def entry(*args: Any, **kwargs: Any) -> T:
        clear_ambient_session()
        enter_worker_context(keep_time=keep_time)
        return fn(*args, **kwargs)

    return entry


def _bind[T](
    fn: Callable[..., T], args: Iterable[Any], kwargs: Mapping[str, Any], *, keep_time: bool
) -> Callable[[], T]:
    context = contextvars.copy_context()
    return functools.partial(context.run, _worker_entry(fn, keep_time=keep_time), *args, **kwargs)


class ContextExecutor(ThreadPoolExecutor):
    def __init__(self, max_workers: int | None = None, thread_name_prefix: str = "", *, keep_time: bool) -> None:
        super().__init__(max_workers=max_workers, thread_name_prefix=thread_name_prefix)
        self._keep_time = keep_time

    def submit[T](self, fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
        return super().submit(_bind(fn, args, kwargs, keep_time=self._keep_time))


class ContextThread(threading.Thread):
    def __init__(
        self, *, target: Callable[..., object], name: str | None = None, daemon: bool | None = None, keep_time: bool
    ) -> None:
        super().__init__(target=_bind(target, (), {}, keep_time=keep_time), name=name, daemon=daemon)


class ContextTimer(threading.Timer):
    def __init__(self, interval: float, function: Callable[[], object], *, keep_time: bool) -> None:
        super().__init__(interval, _bind(function, (), {}, keep_time=keep_time))
