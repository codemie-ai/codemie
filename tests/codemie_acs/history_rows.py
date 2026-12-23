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

from collections.abc import Callable

from sqlalchemy import Row, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from codemie.configs import config
from codemie_acs.repository.audit_settings import set_audit_operation
from codemie_acs.service.mode import AcsMode

SCHEMA = config.DEFAULT_DB_SCHEMA
REQUIRED_CONTEXT = {
    "actor_id": "actor-1",
    "subject_id": "subject-1",
    "correlation_id": "correlation-1",
    "channel": "API",
}
RAW_SETTINGS = frozenset({*REQUIRED_CONTEXT, "epoch"})
OPERATION_SETTINGS = frozenset({"reason", "origin"})

SET_SETTING = text("SELECT set_config(CAST(:name AS text), CAST(:value AS text), true)")
SELECT_EVENTS = text(f"SELECT * FROM {SCHEMA}.acs_history_event ORDER BY occurred_at, event_id")
ROW_IMAGES = "SELECT {schema}.acs_build_row_key(:table, to_jsonb(t)), to_jsonb(t) FROM {schema}.{table} t"
SUBJECT_IDS = text(f"SELECT id FROM {SCHEMA}.acs_subject ORDER BY id")
SWITCH_MODE = text(f"UPDATE {SCHEMA}.acs_mode SET mode = :mode")
REFUSE_EVENT_WRITES = text(
    f"ALTER TABLE {SCHEMA}.acs_history_event ADD CONSTRAINT acs_history_event_refused CHECK (false) NOT VALID"
)
COMMITTED = "committed"
START_SYNC = text(f"UPDATE {SCHEMA}.acs_mode SET sync_started_at = now()")


def set_context(connection: Connection, **settings: object) -> None:
    unknown = set(settings) - RAW_SETTINGS - OPERATION_SETTINGS
    if unknown:
        raise ValueError(f"set_context does not know the settings {sorted(unknown)}")
    raw = {**REQUIRED_CONTEXT, **{name: value for name, value in settings.items() if name in RAW_SETTINGS}}
    for name, value in raw.items():
        if value is not None:
            connection.execute(SET_SETTING, {"name": f"acs.{name}", "value": str(value)})
    operation = {name: settings.get(name) for name in OPERATION_SETTINGS}
    if any(operation.values()):
        with Session(bind=connection) as session:
            set_audit_operation(session, **operation)


def events(engine: Engine) -> list[Row]:
    with engine.connect() as connection:
        return list(connection.execute(SELECT_EVENTS))


def event_ids(engine: Engine) -> set[str]:
    return {event.event_id for event in events(engine)}


def new_events(engine: Engine, known: set[str]) -> list[Row]:
    return [event for event in events(engine) if event.event_id not in known]


def row_images(connection: Connection, table: str) -> dict[str, dict]:
    statement = text(ROW_IMAGES.format(schema=SCHEMA, table=table))
    return dict(connection.execute(statement, {"table": table}).tuples().all())


def subject_ids(engine: Engine) -> list[str]:
    with engine.connect() as connection:
        return list(connection.execute(SUBJECT_IDS).scalars())


def commit_outcome(engine: Engine, work: Callable[[Connection], None]) -> str:
    try:
        with engine.begin() as connection:
            work(connection)
    except DBAPIError as error:
        return str(error.orig)
    return COMMITTED


def switch_mode(engine: Engine, mode: AcsMode) -> None:
    with engine.begin() as connection:
        set_context(connection)
        connection.execute(SWITCH_MODE, {"mode": mode.value})


def start_sync(engine: Engine) -> None:
    with engine.begin() as connection:
        set_context(connection)
        connection.execute(START_SYNC)
