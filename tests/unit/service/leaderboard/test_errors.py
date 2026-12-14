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

import logging

import pytest
from sqlalchemy.exc import IntegrityError

from codemie.service.leaderboard.errors import describe_error, loggable_traceback

EMAIL = "alice@test.com"


def _database_error() -> IntegrityError:
    return IntegrityError(
        "SELECT spend FROM spend_logs WHERE attr_principal = ANY(:aliases)",
        {"aliases": [EMAIL]},
        Exception(f"query failed\nDETAIL:  Failing row contains ({EMAIL})."),
    )


def _wrapped_database_error() -> RuntimeError:
    try:
        raise RuntimeError("spend read failed") from _database_error()
    except RuntimeError as error:
        return error


@pytest.mark.parametrize("error", [_database_error(), _wrapped_database_error()], ids=["direct", "wrapped"])
def test_a_logged_database_error_names_the_failure_but_no_query_value(error, caplog):
    logger = logging.getLogger("leaderboard-errors-test")

    logger.error(f"failed: {describe_error(error)}", exc_info=loggable_traceback(error))

    assert "failed: " in caplog.text
    assert EMAIL not in caplog.text


def test_another_error_keeps_its_traceback():
    error = ValueError("bad season key")

    assert describe_error(error) == "bad season key"
    assert loggable_traceback(error) is error
