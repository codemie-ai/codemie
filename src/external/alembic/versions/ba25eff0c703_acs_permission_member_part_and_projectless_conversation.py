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

"""acs_permission_member_part_and_projectless_conversation: the member marker of a permission and conversation rows without a project (EPMCDME-18009)

Revision ID: ba25eff0c703
Revises: 4d674c6c99d1
Create Date: 2026-12-17 15:00:00.000000
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from codemie_acs.repository.schema_sql import render

revision: str = "ba25eff0c703"
down_revision: Union[str, None] = "4d674c6c99d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACS_PERMISSION_MEMBER_PART_AND_PROJECTLESS_CONVERSATION_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

ALTER TABLE @@SCHEMA@@.acs_permission ADD COLUMN member_part boolean NOT NULL DEFAULT false;

ALTER TABLE @@SCHEMA@@.acs_object ALTER COLUMN project_key DROP NOT NULL;

ALTER TABLE @@SCHEMA@@.acs_object
    ADD CONSTRAINT acs_object_project_unless_conversation CHECK ((type = 'CONVERSATION') = (project_key IS NULL));
"""

COUNT_PROJECTLESS_CONVERSATIONS_SQL = (
    "SELECT count(*) FROM @@SCHEMA@@.acs_object WHERE type = 'CONVERSATION' AND project_key IS NULL"
)
DROP_CHECK_SQL = "ALTER TABLE @@SCHEMA@@.acs_object DROP CONSTRAINT acs_object_project_unless_conversation"
RESTORE_PROJECT_NOT_NULL_SQL = "ALTER TABLE @@SCHEMA@@.acs_object ALTER COLUMN project_key SET NOT NULL"
DROP_MEMBER_PART_SQL = "ALTER TABLE @@SCHEMA@@.acs_permission DROP COLUMN member_part"
CLEAR_REGISTRY_REVISION_SQL = "DELETE FROM @@SCHEMA@@.acs_registry_revision"


def upgrade() -> None:
    op.execute(render(ACS_PERMISSION_MEMBER_PART_AND_PROJECTLESS_CONVERSATION_SQL))


def downgrade() -> None:
    count = op.get_bind().execute(sa.text(render(COUNT_PROJECTLESS_CONVERSATIONS_SQL))).scalar_one()
    if count:
        raise RuntimeError(f"{count} conversation rows in acs_object have no project")
    op.execute(render(DROP_CHECK_SQL))
    op.execute(render(RESTORE_PROJECT_NOT_NULL_SQL))
    op.execute(render(DROP_MEMBER_PART_SQL))
    op.execute(render(CLEAR_REGISTRY_REVISION_SQL))
