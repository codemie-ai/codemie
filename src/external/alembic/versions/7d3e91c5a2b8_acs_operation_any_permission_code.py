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

"""acs_operation_any_permission_code: the permission that lets its holder run an operation on any record (EPMCDME-18010)

Revision ID: 7d3e91c5a2b8
Revises: ba25eff0c703
Create Date: 2026-12-18 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

from codemie_acs.repository.schema_sql import render

revision: str = "7d3e91c5a2b8"
down_revision: Union[str, None] = "ba25eff0c703"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACS_OPERATION_ANY_PERMISSION_CODE_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

ALTER TABLE @@SCHEMA@@.acs_operation ADD COLUMN any_permission_code text REFERENCES @@SCHEMA@@.acs_permission (code);
"""

DROP_ANY_PERMISSION_CODE_SQL = "ALTER TABLE @@SCHEMA@@.acs_operation DROP COLUMN any_permission_code"
CLEAR_REGISTRY_REVISION_SQL = "DELETE FROM @@SCHEMA@@.acs_registry_revision"


def upgrade() -> None:
    op.execute(render(ACS_OPERATION_ANY_PERMISSION_CODE_SQL))


def downgrade() -> None:
    op.execute(render(DROP_ANY_PERMISSION_CODE_SQL))
    op.execute(render(CLEAR_REGISTRY_REVISION_SQL))
