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

"""acs_system_authority: the operations each system authority label may run (EPMCDME-18012)

Revision ID: 178cdb6d0189
Revises: 7d3e91c5a2b8
Create Date: 2026-12-19 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

from codemie_acs.repository.schema_sql import render

revision: str = "178cdb6d0189"
down_revision: Union[str, None] = "7d3e91c5a2b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACS_SYSTEM_AUTHORITY_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_system_authority (
    label text NOT NULL,
    operation_id text NOT NULL,
    CONSTRAINT acs_system_authority_pkey PRIMARY KEY (label, operation_id),
    CONSTRAINT acs_system_authority_operation_fkey FOREIGN KEY (operation_id) REFERENCES @@SCHEMA@@.acs_operation (id)
);
"""

DROP_SYSTEM_AUTHORITY_SQL = "DROP TABLE @@SCHEMA@@.acs_system_authority"
CLEAR_REGISTRY_REVISION_SQL = "DELETE FROM @@SCHEMA@@.acs_registry_revision"


def upgrade() -> None:
    op.execute(render(ACS_SYSTEM_AUTHORITY_SQL))


def downgrade() -> None:
    op.execute(render(DROP_SYSTEM_AUTHORITY_SQL))
    op.execute(render(CLEAR_REGISTRY_REVISION_SQL))
