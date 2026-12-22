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

"""acs_mode_table: the persisted access-control mode, one row, starting in legacy (EPMCDME-17997)

Revision ID: c41e7a95d0b2
Revises: c7d1f3a5b9e2
Create Date: 2026-12-10 11:00:00.000000

Creates ``acs_mode`` with its single row (``legacy``, epoch 1, native-first off) and no other change to the schema. The
SQL names its schema with a placeholder that the upgrade replaces with the DEFAULT_DB_SCHEMA setting. The downgrade
drops only this table.
"""

from typing import Sequence, Union

from alembic import op

from codemie_acs.repository.schema_sql import configured_schema, render

revision: str = "c41e7a95d0b2"
down_revision: Union[str, None] = "c7d1f3a5b9e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACS_MODE_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
--
-- Licensed under the Apache License, Version 2.0 (the "License");
-- you may not use this file except in compliance with the License.
-- You may obtain a copy of the License at
--
--     http://www.apache.org/licenses/LICENSE-2.0
--
-- Unless required by applicable law or agreed to in writing, software
-- distributed under the License is distributed on an "AS IS" BASIS,
-- WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
-- See the License for the specific language governing permissions and
-- limitations under the License.

CREATE TABLE @@SCHEMA@@.acs_mode (
    mode text NOT NULL,
    mode_started_at timestamptz NOT NULL,
    epoch bigint NOT NULL,
    first_activating_epoch bigint,
    sync_started_at timestamptz,
    cutover_completed_at timestamptz,
    revert_period_ends_at timestamptz,
    native_first boolean NOT NULL DEFAULT false,
    CONSTRAINT acs_mode_mode_valid CHECK (mode IN ('legacy', 'shadow', 'activating', 'enforce')),
    CONSTRAINT acs_mode_epoch_at_least_one CHECK (epoch >= 1)
);
CREATE UNIQUE INDEX acs_mode_single_row ON @@SCHEMA@@.acs_mode ((true));
INSERT INTO @@SCHEMA@@.acs_mode (mode, mode_started_at, epoch) VALUES ('legacy', now(), 1);
"""


def upgrade() -> None:
    op.execute(render(ACS_MODE_SQL))


def downgrade() -> None:
    op.drop_table("acs_mode", schema=configured_schema())
