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

from typing import Final

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

TEMPORARY_ERROR_CLASSES: Final = frozenset({"08", "25", "40", "53", "55", "57", "58"})


def sqlstate_of(error: BaseException) -> str | None:
    return getattr(getattr(error, "orig", None), "pgcode", None)


def is_temporary(error: BaseException) -> bool:
    if not isinstance(error, DBAPIError):
        return False
    sqlstate = sqlstate_of(error)
    if error.connection_invalidated:
        return True
    if sqlstate is None:
        return isinstance(error, OperationalError | InterfaceError)
    return sqlstate[:2] in TEMPORARY_ERROR_CLASSES
