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

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Final

from sqlalchemy import Result, TextClause, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from codemie.configs import config

QUERY_CANCELED_SQLSTATE: Final = "57014"
TIMEOUT_PARAM: Final = "acs_timeout_ms"
PREVIOUS_PARAMS: Final = ("acs_previous_timeout", "acs_previous_jit", "acs_previous_workers")

SET_LIST_SETTINGS = text(
    "WITH prev AS (SELECT current_setting('statement_timeout') AS acs_previous_timeout, "
    "current_setting('jit') AS acs_previous_jit, "
    "current_setting('max_parallel_workers_per_gather') AS acs_previous_workers) "
    "SELECT prev.*, set_config('statement_timeout', :acs_timeout_ms, true), set_config('jit', 'off', true), "
    "set_config('max_parallel_workers_per_gather', '0', true) FROM prev"
)
RESTORE_SETTINGS = text(
    "SELECT set_config('statement_timeout', :acs_previous_timeout, true), "
    "set_config('jit', :acs_previous_jit, true), "
    "set_config('max_parallel_workers_per_gather', :acs_previous_workers, true)"
)


class StatementTimeoutStopped(Exception):
    pass


class StatementTimeoutNotSet(Exception):
    pass


def _stopped_at_timeout(error: DBAPIError) -> bool:
    return getattr(error.orig, "pgcode", None) == QUERY_CANCELED_SQLSTATE


def _run_setting(session: Session, statement: TextClause, params: dict[str, str]) -> Result:
    try:
        return session.execute(statement, params)
    except DBAPIError as error:
        raise StatementTimeoutNotSet from error


@contextmanager
def list_settings_hook(session: Session) -> Iterator[None]:
    timeout = {TIMEOUT_PARAM: str(config.ACS_LIST_STATEMENT_TIMEOUT_MS)}
    row = _run_setting(session, SET_LIST_SETTINGS, timeout).mappings().one()
    previous = {name: row[name] for name in PREVIOUS_PARAMS}
    try:
        yield
    except DBAPIError as error:
        if _stopped_at_timeout(error):
            raise StatementTimeoutStopped from error
        raise
    except BaseException:
        _run_setting(session, RESTORE_SETTINGS, previous)
        raise
    _run_setting(session, RESTORE_SETTINGS, previous)
