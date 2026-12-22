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

from enum import IntEnum
from typing import Final

from sqlalchemy import Integer, cast, func, select
from sqlalchemy.engine import Connection

ACS_LOCK_NAMESPACE: Final = 0x0041_4353


class AcsLockKey(IntEnum):
    REGISTRY = 1


def xact_lock(connection: Connection, key: AcsLockKey) -> None:
    connection.execute(select(func.pg_advisory_xact_lock(cast(ACS_LOCK_NAMESPACE, Integer), cast(int(key), Integer))))
