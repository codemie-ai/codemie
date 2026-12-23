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

from datetime import UTC, datetime, timedelta
from itertools import count

from codemie_acs.service import native

PINNED_DECISION_TIME = datetime(2031, 5, 17, 9, 30, 15, 123456, tzinfo=UTC)


def pin_decision_time(monkeypatch) -> datetime:
    reads = count()

    class MovingDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return PINNED_DECISION_TIME + timedelta(seconds=next(reads))

    monkeypatch.setattr(native, "datetime", MovingDatetime)
    return PINNED_DECISION_TIME
