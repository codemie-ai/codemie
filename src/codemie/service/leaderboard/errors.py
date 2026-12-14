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

"""What the leaderboard stores and logs about an error: database errors carry query values, e-mails among them."""

from __future__ import annotations

from sqlalchemy.exc import StatementError

MAX_ERROR_LENGTH = 1000


def describe_error(error: BaseException) -> str:
    """Describe an error briefly; a database error loses its statement, parameters and row."""
    if isinstance(error, StatementError):
        driver_message = str(error.orig).partition("\n")[0]
        description = f"{type(error).__name__}: {driver_message}"
    else:
        description = str(error).strip() or type(error).__name__
    return description[:MAX_ERROR_LENGTH]


def loggable_traceback(error: BaseException) -> BaseException | None:
    """The error for `exc_info`, or None when its traceback would print a database query's values."""
    link: BaseException | None = error
    while link is not None:
        if isinstance(link, StatementError):
            return None
        link = link.__cause__ or link.__context__
    return error
