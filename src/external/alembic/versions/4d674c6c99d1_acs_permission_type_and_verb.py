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

"""acs_permission_type_and_verb: the object type and verb a permission is held for (EPMCDME-18008)

Revision ID: 4d674c6c99d1
Revises: 0468dbbb3167
Create Date: 2026-12-17 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

from codemie_acs.repository.schema_sql import render

revision: str = "4d674c6c99d1"
down_revision: Union[str, None] = "0468dbbb3167"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACS_PERMISSION_TYPE_AND_VERB_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

ALTER TABLE @@SCHEMA@@.acs_permission ADD COLUMN type @@SCHEMA@@.acs_object_type, ADD COLUMN verb @@SCHEMA@@.acs_verb;
"""

DROP_COLUMNS_SQL = "ALTER TABLE @@SCHEMA@@.acs_permission DROP COLUMN verb, DROP COLUMN type"
CLEAR_REGISTRY_REVISION_SQL = "DELETE FROM @@SCHEMA@@.acs_registry_revision"


def upgrade() -> None:
    op.execute(render(ACS_PERMISSION_TYPE_AND_VERB_SQL))


def downgrade() -> None:
    op.execute(render(DROP_COLUMNS_SQL))
    op.execute(render(CLEAR_REGISTRY_REVISION_SQL))
