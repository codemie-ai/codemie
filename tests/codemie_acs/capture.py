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
import json
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from codemie.configs.logger import logger


ESCAPED_METRIC_PREFIX = '{\\"metric_name\\"'


@dataclasses.dataclass(frozen=True)
class Logged:
    message: str
    level: int
    exc_info: tuple | None = None


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[Logged] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(Logged(record.getMessage(), record.levelno, record.exc_info))


@contextmanager
def log_records() -> Iterator[list[Logged]]:
    handler = _Capture()
    logger.handlers.insert(0, handler)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)


def check_failure_records(records: Sequence[Logged]) -> list[Logged]:
    return [record for record in records if record.message.startswith("acs_check_failed:")]


def metric_names(records: Sequence[Logged]) -> list[str]:
    return [
        json.loads(json.loads(f'"{record.message}"'))["metric_name"]
        for record in records
        if record.message.startswith(ESCAPED_METRIC_PREFIX)
    ]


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


SETTING_NAMES = (
    "acs.actor_id",
    "acs.subject_id",
    "acs.correlation_id",
    "acs.channel",
    "acs.epoch",
    "acs.reason",
    "acs.origin",
)
_SETTINGS_SQL = text(
    "SELECT " + ", ".join(f"NULLIF(current_setting('{name}', true), '') AS \"{name}\"" for name in SETTING_NAMES)
)


NO_OP_WRITE = text("DO $$ BEGIN END $$")


def settings(connection_or_session) -> dict[str, str | None]:
    return dict(connection_or_session.execute(_SETTINGS_SQL).mappings().one())


def settings_at_a_write(connection_or_session) -> dict[str, str | None]:
    connection_or_session.execute(NO_OP_WRITE)
    return settings(connection_or_session)


async def settings_at_a_write_async(connection_or_session) -> dict[str, str | None]:
    await connection_or_session.execute(NO_OP_WRITE)
    result = await connection_or_session.execute(_SETTINGS_SQL)
    return dict(result.mappings().one())


def set_mode(sync_engine: Engine, mode: str) -> None:
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE acs_mode SET mode = :m"), {"m": mode})
