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

"""add_workspace_file_sync: the chat-side mirror of the sandbox's files (EPMCDME-18557)

Revision ID: a9c4e7b2d5f1
Revises: c7d8e9f0a1b2
Create Date: 2026-12-15 10:00:00.000000

* ``agent_workspace_files``: ``source`` (``chat`` or ``sandbox``), ``sync_state`` (``synced``, ``pending_put``,
  ``pending_delete`` or ``refused``), ``sync_reason``, ``confirmed_sha256``, ``file_id``, ``delivered_path``, the
  uploader's blob identity of a delivered attachment (``origin_blob_owner``, ``origin_blob_name``) and the path a
  turn-artifact card reads through (``reference_path``). Existing rows are ``chat`` and ``synced``.
* ``agent_workspace_files``: the unique ``(workspace_id, path)`` constraint becomes a unique index that leaves a staged
  upload (``pending_put``) out, so an upload may wait next to the file it replaces.
* ``agent_workspaces.pending_notes``: notes about the sandbox's files the minion has not been told yet.
* ``codeminions_bindings``: ``supports_files`` (the hello advertised the ``file`` part), ``start_id`` (the host
  process of the last hello) and ``mirrored_start_id`` (the host process the chat workspace was last mirrored under).
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a9c4e7b2d5f1"
down_revision: Union[str, Sequence[str], None] = "c7d8e9f0a1b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FILES = "agent_workspace_files"
WORKSPACES = "agent_workspaces"
BINDINGS = "codeminions_bindings"
PATH_UNIQUE = "uq_agent_workspace_files_workspace_path"


def upgrade() -> None:
    op.add_column(FILES, sa.Column("source", sa.String(), nullable=False, server_default="chat"))
    op.add_column(FILES, sa.Column("sync_state", sa.String(), nullable=False, server_default="synced"))
    op.add_column(FILES, sa.Column("sync_reason", sa.String(), nullable=True))
    op.add_column(FILES, sa.Column("confirmed_sha256", sa.String(), nullable=True))
    op.add_column(FILES, sa.Column("file_id", sa.String(), nullable=True))
    op.add_column(FILES, sa.Column("delivered_path", sa.String(), nullable=True))
    op.add_column(FILES, sa.Column("origin_blob_owner", sa.String(), nullable=True))
    op.add_column(FILES, sa.Column("origin_blob_name", sa.String(), nullable=True))
    op.add_column(FILES, sa.Column("reference_path", sa.String(), nullable=True))
    op.drop_constraint(PATH_UNIQUE, FILES, type_="unique")
    op.create_index(
        PATH_UNIQUE,
        FILES,
        ["workspace_id", "path"],
        unique=True,
        postgresql_where=sa.text("sync_state <> 'pending_put'"),
    )
    op.add_column(WORKSPACES, sa.Column("pending_notes", sa.JSON(), nullable=True))
    op.add_column(BINDINGS, sa.Column("supports_files", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(BINDINGS, sa.Column("start_id", sa.String(), nullable=True))
    op.add_column(BINDINGS, sa.Column("mirrored_start_id", sa.String(), nullable=True))


def downgrade() -> None:
    """Not exact: the sync columns and their data are dropped, and a staged upload that shares its path with another
    row is deleted to bring the old unique constraint back."""
    op.drop_column(BINDINGS, "mirrored_start_id")
    op.drop_column(BINDINGS, "start_id")
    op.drop_column(BINDINGS, "supports_files")
    op.drop_column(WORKSPACES, "pending_notes")
    op.drop_index(PATH_UNIQUE, table_name=FILES)
    # Only a staged upload (pending_put) could share a (workspace_id, path) with another row: delete it, keeping the
    # other row (of two staged ones, the one with the smaller id).
    op.execute(
        sa.text(
            "DELETE FROM agent_workspace_files AS staged USING agent_workspace_files AS other "
            "WHERE staged.sync_state = 'pending_put' AND other.workspace_id = staged.workspace_id "
            "AND other.path = staged.path AND other.id <> staged.id "
            "AND (other.sync_state <> 'pending_put' OR other.id < staged.id)"
        )
    )
    op.create_unique_constraint(PATH_UNIQUE, FILES, ["workspace_id", "path"])
    for column in (
        "reference_path",
        "origin_blob_name",
        "origin_blob_owner",
        "delivered_path",
        "file_id",
        "confirmed_sha256",
        "sync_reason",
        "sync_state",
        "source",
    ):
        op.drop_column(FILES, column)
