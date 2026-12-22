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

from datetime import UTC, datetime

import pytest

from codemie_acs.service.context import AcsTime, mode_status
from codemie_acs.service.mode import AcsMode

STARTED_AT = datetime(2026, 12, 1, 8, 30, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (AcsTime(AcsMode.LEGACY, 1, None), (AcsMode.LEGACY, False, False)),
        (AcsTime(AcsMode.LEGACY, 1, None, STARTED_AT), (AcsMode.LEGACY, False, True)),
        (AcsTime(AcsMode.SHADOW, 2, None, STARTED_AT), (AcsMode.SHADOW, False, True)),
        (AcsTime(AcsMode.LEGACY, 5, 3, STARTED_AT), (AcsMode.LEGACY, True, True)),
        (AcsTime(AcsMode.SHADOW, 5, 3, STARTED_AT), (AcsMode.SHADOW, True, True)),
        (AcsTime(AcsMode.ACTIVATING, 3, 3, STARTED_AT), (AcsMode.ACTIVATING, False, True)),
        (AcsTime(AcsMode.ENFORCE, 4, 3, STARTED_AT), (AcsMode.ENFORCE, False, True)),
    ],
)
def test_mode_status_truth_table(now, expected):
    assert mode_status(now) == expected
