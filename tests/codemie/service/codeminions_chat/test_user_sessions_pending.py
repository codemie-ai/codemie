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

"""A stored pending answer wakes the session feed in the same transaction (EPMCDME-19131)."""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from codemie.service import feed_wake
from codemie.service.codeminions_chat import user_sessions
from codemie.service.codeminions_chat.user_sessions import CodeMinionUserSessions


@pytest.mark.parametrize(("stored", "keys"), [(True, {"session:s-1"}), (False, set())])
def test_a_stored_answer_marks_the_session_key_before_the_commit(stored, keys):
    db = MagicMock()
    db.info = {}
    seen = []
    db.commit.side_effect = lambda: seen.append(set(db.info.get("feed_wake_keys", set())))

    @contextmanager
    def fake_session(_engine):
        yield db

    sessions = CodeMinionUserSessions.__new__(CodeMinionUserSessions)
    sessions._repo = MagicMock()
    with (
        patch.object(user_sessions, "get_session", fake_session),
        patch.object(user_sessions.pending_answers, "store", return_value=stored),
    ):
        assert sessions._store_pending("s-1", "q-1", "yes") is stored

    assert seen == [keys]
    assert feed_wake.take(db) == keys
