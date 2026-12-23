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

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Connection, select
from sqlalchemy.orm import Session

from codemie_acs.models import acs_mode


@dataclass(frozen=True)
class ModeRow:
    mode: str
    epoch: int
    first_activating_epoch: int | None
    sync_started_at: datetime | None = None


def read_mode_row(session: Session | Connection) -> ModeRow | None:
    row = session.execute(
        select(acs_mode.c.mode, acs_mode.c.epoch, acs_mode.c.first_activating_epoch, acs_mode.c.sync_started_at)
    ).first()
    return None if row is None else ModeRow(row.mode, row.epoch, row.first_activating_epoch, row.sync_started_at)
