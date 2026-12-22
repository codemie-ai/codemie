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
PREVIOUS_PARAM: Final = "acs_previous_timeout"

SET_TIMEOUT = text(
    "WITH prev AS (SELECT current_setting('statement_timeout') AS v) "
    "SELECT prev.v, set_config('statement_timeout', :acs_timeout_ms, true) FROM prev"
)
RESTORE_TIMEOUT = text("SELECT set_config('statement_timeout', :acs_previous_timeout, true)")


class StatementTimeoutStopped(Exception):
    pass


class StatementTimeoutNotSet(Exception):
    pass


def _stopped_at_timeout(error: DBAPIError) -> bool:
    return getattr(error.orig, "pgcode", None) == QUERY_CANCELED_SQLSTATE


def _set_timeout(session: Session, statement: TextClause, params: dict[str, str]) -> Result:
    try:
        return session.execute(statement, params)
    except DBAPIError as error:
        raise StatementTimeoutNotSet from error


@contextmanager
def statement_timeout_hook(session: Session) -> Iterator[None]:
    timeout = {TIMEOUT_PARAM: str(config.ACS_LIST_STATEMENT_TIMEOUT_MS)}
    previous = _set_timeout(session, SET_TIMEOUT, timeout).scalar_one()
    try:
        yield
    except DBAPIError as error:
        if _stopped_at_timeout(error):
            raise StatementTimeoutStopped from error
        raise
    except BaseException:
        _set_timeout(session, RESTORE_TIMEOUT, {PREVIOUS_PARAM: previous})
        raise
    _set_timeout(session, RESTORE_TIMEOUT, {PREVIOUS_PARAM: previous})
