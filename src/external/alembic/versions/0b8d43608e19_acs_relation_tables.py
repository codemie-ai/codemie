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

"""acs_relation_tables: the native ACS relation tables and their enum types (EPMCDME-17999)

Revision ID: 0b8d43608e19
Revises: c41e7a95d0b2
Create Date: 2026-12-10 15:00:00.000000

Creates the enum types acs_grade, acs_verb, acs_principal_kind and acs_object_type and the tables acs_subject,
acs_project, acs_member, acs_grade_verb, acs_object and acs_grant, with the verbs of each grade in acs_grade_verb. The
SQL names its schema with a placeholder that the upgrade replaces with the DEFAULT_DB_SCHEMA setting. No legacy table
or row is touched. The downgrade drops the six tables, then the four enum types.
"""

from typing import Sequence, Union

from alembic import op

from codemie_acs.repository.schema_sql import configured_schema, render

revision: str = "0b8d43608e19"
down_revision: Union[str, None] = "c41e7a95d0b2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("acs_grant", "acs_object", "acs_grade_verb", "acs_member", "acs_project", "acs_subject")
ENUM_TYPES = ("acs_object_type", "acs_principal_kind", "acs_verb", "acs_grade")

ACS_ENUM_TYPES_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TYPE @@SCHEMA@@.acs_grade AS ENUM ('VIEW', 'USE', 'VIEW_USE', 'EDIT', 'MANAGE');
CREATE TYPE @@SCHEMA@@.acs_verb AS ENUM ('VIEW', 'USE', 'EDIT', 'MANAGE');
CREATE TYPE @@SCHEMA@@.acs_principal_kind AS ENUM ('USER', 'PROJECT', 'EVERYONE');
CREATE TYPE @@SCHEMA@@.acs_object_type AS ENUM ('ASSISTANT', 'DATA_SOURCE', 'WORKFLOW', 'INTEGRATION', 'SKILL', 'CONVERSATION', 'HOSTED_APPLICATION');
"""

ACS_SUBJECT_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_subject (
    id text NOT NULL,
    active boolean NOT NULL DEFAULT true,
    external boolean NOT NULL DEFAULT false,
    CONSTRAINT acs_subject_pkey PRIMARY KEY (id),
    CONSTRAINT acs_subject_id_not_blank CHECK (btrim(id) <> '')
);
"""

ACS_PROJECT_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_project (
    project_key bigint GENERATED ALWAYS AS IDENTITY NOT NULL,
    ended_at timestamptz,
    CONSTRAINT acs_project_pkey PRIMARY KEY (project_key)
);
"""

ACS_MEMBER_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_member (
    subject_id text NOT NULL,
    project_key bigint NOT NULL,
    CONSTRAINT acs_member_pkey PRIMARY KEY (subject_id, project_key),
    CONSTRAINT acs_member_subject_fkey FOREIGN KEY (subject_id) REFERENCES @@SCHEMA@@.acs_subject (id),
    CONSTRAINT acs_member_project_fkey FOREIGN KEY (project_key) REFERENCES @@SCHEMA@@.acs_project (project_key)
);
CREATE INDEX acs_member_project_ix ON @@SCHEMA@@.acs_member (project_key, subject_id);
"""

ACS_GRADE_VERB_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_grade_verb (
    grade @@SCHEMA@@.acs_grade NOT NULL,
    verb @@SCHEMA@@.acs_verb NOT NULL,
    CONSTRAINT acs_grade_verb_pkey PRIMARY KEY (grade, verb)
);
INSERT INTO @@SCHEMA@@.acs_grade_verb (grade, verb) VALUES
    ('VIEW', 'VIEW'),
    ('USE', 'USE'),
    ('VIEW_USE', 'VIEW'),
    ('VIEW_USE', 'USE'),
    ('EDIT', 'VIEW'),
    ('EDIT', 'USE'),
    ('EDIT', 'EDIT'),
    ('MANAGE', 'VIEW'),
    ('MANAGE', 'USE'),
    ('MANAGE', 'EDIT'),
    ('MANAGE', 'MANAGE');
"""

ACS_OBJECT_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_object (
    type @@SCHEMA@@.acs_object_type NOT NULL,
    id text NOT NULL,
    project_key bigint NOT NULL,
    owner_id text,
    CONSTRAINT acs_object_pkey PRIMARY KEY (type, id),
    CONSTRAINT acs_object_project_fkey FOREIGN KEY (project_key) REFERENCES @@SCHEMA@@.acs_project (project_key)
);
CREATE INDEX acs_object_owner_ix ON @@SCHEMA@@.acs_object (owner_id, type);
CREATE INDEX acs_object_project_ix ON @@SCHEMA@@.acs_object (project_key, type);
"""

ACS_GRANT_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_grant (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    object_type @@SCHEMA@@.acs_object_type NOT NULL,
    object_id text NOT NULL,
    principal_kind @@SCHEMA@@.acs_principal_kind NOT NULL,
    principal_id text,
    grade @@SCHEMA@@.acs_grade NOT NULL,
    CONSTRAINT acs_grant_pkey PRIMARY KEY (id),
    CONSTRAINT acs_grant_object_fkey FOREIGN KEY (object_type, object_id) REFERENCES @@SCHEMA@@.acs_object (type, id),
    CONSTRAINT acs_grant_principal_id_for_user CHECK ((principal_kind = 'USER') = (principal_id IS NOT NULL))
);
CREATE INDEX acs_grant_user_ix ON @@SCHEMA@@.acs_grant (principal_id, object_type, object_id) WHERE principal_kind = 'USER';
CREATE INDEX acs_grant_object_ix ON @@SCHEMA@@.acs_grant (object_type, object_id, principal_kind);
CREATE INDEX acs_grant_everyone_ix ON @@SCHEMA@@.acs_grant (object_type, object_id) WHERE principal_kind = 'EVERYONE';
"""

SOURCES = (
    ACS_ENUM_TYPES_SQL,
    ACS_SUBJECT_SQL,
    ACS_PROJECT_SQL,
    ACS_MEMBER_SQL,
    ACS_GRADE_VERB_SQL,
    ACS_OBJECT_SQL,
    ACS_GRANT_SQL,
)


def upgrade() -> None:
    for source in SOURCES:
        op.execute(render(source))


def downgrade() -> None:
    schema = configured_schema()
    for table in TABLES:
        op.drop_table(table, schema=schema)
    for enum_type in ENUM_TYPES:
        op.execute(f"DROP TYPE {schema}.{enum_type}")
