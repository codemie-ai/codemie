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

"""The conversation lock on a real PostgreSQL: a held conversation is skipped, another one never waits (C6).

Needs an isolated PostgreSQL database (``HOSTED_TEST_DATABASE_URL``).
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine

from codemie.service.codeminions_chat.conversation_lock import ConversationLock

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def lock():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    yield ConversationLock(engine)
    engine.dispose()


def test_second_holder_skipped_while_held(lock):
    conversation = f"c-{uuid.uuid4()}"

    with lock.acquire(conversation) as first:
        assert first is True
        with lock.acquire(conversation) as second:
            assert second is False

    with lock.acquire(conversation) as again:
        assert again is True


def test_other_conversations_do_not_block_each_other(lock):
    one, two = f"c-{uuid.uuid4()}", f"c-{uuid.uuid4()}"

    with lock.acquire(one) as first, lock.acquire(two) as second:
        assert first is True
        assert second is True


def test_lock_is_released_when_the_body_raises(lock):
    conversation = f"c-{uuid.uuid4()}"

    with pytest.raises(RuntimeError):
        with lock.acquire(conversation):
            raise RuntimeError("boom")

    with lock.acquire(conversation) as taken:
        assert taken is True
