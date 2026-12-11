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

"""The four turn columns belong to targeted UPDATEs: `Conversation.update()` never writes them (AC8) and the API
never shows them. The CodeMinion history tombstones are excluded from that write the same way."""

from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlmodel import Session

from codemie.rest_api.models.conversation import TURN_COLUMNS, Conversation

TURN = ("active_turn_id", "active_turn_source", "active_turn_owner", "turn_stop_requested")


@compiles(JSONB, "sqlite")
def _jsonb_as_json_on_sqlite(type_, compiler, **kw):
    return "JSON"


@pytest.fixture()
def engine():
    engine = create_engine("sqlite:///:memory:")
    Conversation.__table__.create(engine)
    return engine


def test_turn_columns_constant_names_the_four_columns():
    assert TURN_COLUMNS == TURN
    assert (*TURN, "history_tombstones") == Conversation._MERGE_EXCLUDED_COLUMNS


def test_turn_columns_are_not_part_of_the_api():
    conversation = Conversation(conversation_id="c1", active_turn_id="t1", turn_stop_requested=True)

    assert not set(TURN) & set(conversation.model_dump())


def test_turn_columns_default_to_no_turn():
    conversation = Conversation(conversation_id="c1")

    assert (conversation.active_turn_id, conversation.active_turn_source, conversation.active_turn_owner) == (
        None,
        None,
        None,
    )
    assert conversation.turn_stop_requested is False


def test_update_from_a_stale_instance_leaves_the_turn_columns_as_a_raw_update_wrote_them(engine):
    conversation = Conversation(id="row-1", conversation_id="c1", user_id="u1")
    with patch.object(Conversation, "get_engine", return_value=engine):
        conversation.save()
        with Session(engine) as session:
            session.execute(
                text(
                    "UPDATE conversations SET active_turn_id='t1', active_turn_source='assistant',"
                    " active_turn_owner=42, turn_stop_requested=1 WHERE id='row-1'"
                )
            )
            session.commit()

        conversation.pinned = True  # the stale instance still holds the empty turn columns
        conversation.update()

    with Session(engine) as session:
        row = session.execute(
            text(
                "SELECT active_turn_id, active_turn_source, active_turn_owner, turn_stop_requested, pinned"
                " FROM conversations WHERE id='row-1'"
            )
        ).one()
    assert tuple(row) == ("t1", "assistant", 42, 1, 1)
    assert (conversation.active_turn_id, conversation.active_turn_owner) == ("t1", 42)


def test_the_minion_tombstone_list_is_a_column_update_never_writes():
    assert "history_tombstones" in Conversation.__table__.c
    assert "history_tombstones" in Conversation._MERGE_EXCLUDED_COLUMNS
