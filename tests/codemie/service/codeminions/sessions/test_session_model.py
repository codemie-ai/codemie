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

"""``is_after_clear``: the one rule of whether an event ordinal comes after the session's last Clear."""

from __future__ import annotations

import pytest

from codemie.rest_api.models.codeminions import CodeMinionsSession
from codemie.service.codeminions.sessions.session_model import is_after_clear


@pytest.mark.parametrize(
    ("reset_seq", "ordinal", "expected"),
    [
        (None, 0, True),  # never cleared: everything is after, the virtual entry included
        (None, 5, True),
        (0, 0, True),
        (0, 3, True),
        (4, 0, False),  # cleared: the virtual entry is before the Clear
        (4, 4, False),
        (4, 5, True),
    ],
)
def test_is_after_clear(reset_seq, ordinal, expected):
    session = CodeMinionsSession(id="s-1", user_id="u", task="t", configuration={}, reset_seq=reset_seq)

    assert is_after_clear(session, ordinal) is expected
