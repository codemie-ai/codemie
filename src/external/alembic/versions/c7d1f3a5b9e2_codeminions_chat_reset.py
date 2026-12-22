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

"""codeminions_chat_reset: the Clear lifecycle of a CodeMinion chat (EPMCDME-19144)

Revision ID: c7d1f3a5b9e2
Revises: 5b8e3a7c9d14
Create Date: 2026-12-16 14:00:00.000000

* ``codeminions_sessions.reset_epoch``: how many times the chat was cleared (names the session's agent message).
* ``reset_seq``: the newest event ordinal at the last Clear; the live feed starts after it.
* ``reset_owed``: what the host still owes after a Clear: NULL, ``reset`` or ``start``.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c7d1f3a5b9e2"
down_revision: Union[str, Sequence[str], None] = "5b8e3a7c9d14"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SESSIONS = "codeminions_sessions"


def upgrade() -> None:
    op.add_column(SESSIONS, sa.Column("reset_epoch", sa.Integer(), nullable=False, server_default="0"))
    op.add_column(SESSIONS, sa.Column("reset_seq", sa.Integer(), nullable=True))
    op.add_column(SESSIONS, sa.Column("reset_owed", sa.Text(), nullable=True))


def downgrade() -> None:
    for column in (
        "reset_owed",
        "reset_seq",
        "reset_epoch",
    ):
        op.drop_column(SESSIONS, column)
