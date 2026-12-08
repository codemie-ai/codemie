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

"""conversation_turn_columns: the live turn of a conversation lives on its row (EPMCDME-17754)

Revision ID: 9d3b6e0a4f17
Revises: 5c2f8a1d7e94
Create Date: 2026-12-03 10:05:00.000000

Adds the four ``conversations`` columns of the one active turn: ``active_turn_id``, ``active_turn_source``,
``active_turn_owner`` (the owning process's advisory-lock key) and ``turn_stop_requested``. The nullable columns and
the constant default are catalog-only changes, but ``conversations`` is hot, so the DDL gives up after 5 seconds
instead of queueing behind a long transaction and blocking every reader.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "9d3b6e0a4f17"
down_revision: Union[str, None] = "5c2f8a1d7e94"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CONVERSATIONS = "conversations"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(CONVERSATIONS, sa.Column("active_turn_id", sa.String(), nullable=True))
    op.add_column(CONVERSATIONS, sa.Column("active_turn_source", sa.String(), nullable=True))
    op.add_column(CONVERSATIONS, sa.Column("active_turn_owner", sa.BigInteger(), nullable=True))
    op.add_column(
        CONVERSATIONS,
        sa.Column("turn_stop_requested", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )


def downgrade() -> None:
    op.drop_column(CONVERSATIONS, "turn_stop_requested")
    op.drop_column(CONVERSATIONS, "active_turn_owner")
    op.drop_column(CONVERSATIONS, "active_turn_source")
    op.drop_column(CONVERSATIONS, "active_turn_id")
