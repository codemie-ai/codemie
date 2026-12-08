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

from sqlalchemy import create_engine
from sqlmodel import Session

from codemie.service.feed_wake import conversation_key, mark, session_ids, session_key, take


def test_keys_are_prefixed_by_their_kind():
    assert session_key("s-1") == "session:s-1"
    assert conversation_key("c-1") == "conversation:c-1"


def test_session_ids_keeps_only_session_keys():
    keys = {session_key("a"), session_key("b"), conversation_key("a"), "session:", "other"}
    assert session_ids(keys) == {"a", "b"}


def test_take_returns_marked_keys_once():
    engine = create_engine("sqlite://")
    with Session(engine) as db:
        assert take(db) == set()
        mark(db, session_key("s"))
        mark(db, conversation_key("c"))
        mark(db, session_key("s"))
        assert take(db) == {"session:s", "conversation:c"}
        assert take(db) == set()
    engine.dispose()
