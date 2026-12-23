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

"""acs_id_hash_indexes: a hash index on the id column of acs_object, acs_grant and assistants (EPMCDME-18026)

Revision ID: d2a9f4c17b35
Revises: 8c59671668c8
Create Date: 2026-12-22 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

from codemie_acs.repository.schema_sql import render

revision: str = "d2a9f4c17b35"
down_revision: Union[str, None] = "8c59671668c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

ACS_OBJECT_ID_HASH_INDEX_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE INDEX acs_object_id_hash_ix ON @@SCHEMA@@.acs_object USING hash (id);
"""

ACS_GRANT_OBJECT_ID_HASH_INDEX_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE INDEX acs_grant_object_id_hash_ix ON @@SCHEMA@@.acs_grant USING hash (object_id);
"""

ASSISTANTS_ID_HASH_INDEX_SQL = """CREATE INDEX acs_assistants_id_hash ON @@SCHEMA@@.assistants USING hash (id);
"""

DROP_ID_HASH_INDEXES_SQL = """DROP INDEX @@SCHEMA@@.acs_assistants_id_hash;
DROP INDEX @@SCHEMA@@.acs_grant_object_id_hash_ix;
DROP INDEX @@SCHEMA@@.acs_object_id_hash_ix;
"""


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(render(ACS_OBJECT_ID_HASH_INDEX_SQL))
    op.execute(render(ACS_GRANT_OBJECT_ID_HASH_INDEX_SQL))
    op.execute(render(ASSISTANTS_ID_HASH_INDEX_SQL))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(render(DROP_ID_HASH_INDEXES_SQL))
