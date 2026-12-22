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

import dataclasses
import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from codemie.configs.logger import logger


@dataclasses.dataclass(frozen=True)
class Logged:
    message: str
    level: int


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[Logged] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(Logged(record.getMessage(), record.levelno))


@contextmanager
def log_records() -> Iterator[list[Logged]]:
    handler = _Capture()
    logger.handlers.insert(0, handler)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)


@contextmanager
def statements() -> Iterator[list[str]]:
    executed: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        executed.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield executed
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def mode_reads(executed: list[str]) -> list[str]:
    return [s for s in executed if "acs_mode" in s and s.lstrip().upper().startswith("SELECT")]


def set_mode(sync_engine: Engine, mode: str) -> None:
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE acs_mode SET mode = :m"), {"m": mode})
