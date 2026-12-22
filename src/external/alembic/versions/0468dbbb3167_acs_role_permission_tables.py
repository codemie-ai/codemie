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

"""acs_role_permission_tables: the ACS role, permission, assignment and override tables (EPMCDME-18002)

Revision ID: 0468dbbb3167
Revises: 0b8d43608e19
Create Date: 2026-12-13 12:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

from codemie_acs.repository.schema_sql import configured_schema, render

revision: str = "0468dbbb3167"
down_revision: Union[str, None] = "0b8d43608e19"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = (
    "acs_registry_revision",
    "acs_evidence_gap",
    "acs_sync_error",
    "acs_override",
    "acs_override_reason",
    "acs_assignment",
    "acs_project_name",
    "acs_role_permission",
    "acs_role",
    "acs_operation",
    "acs_type_rule",
    "acs_permission",
)
ENUM_TYPES = (
    "acs_evidence_gap_rule",
    "acs_sync_error_source",
    "acs_override_effect",
    "acs_role_permission_source",
    "acs_operation_verb",
    "acs_permission_class",
)
OBJECT_TYPE_FKEY = "acs_object_type_fkey"

ACS_ACCESS_ENUM_TYPES_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TYPE @@SCHEMA@@.acs_permission_class AS ENUM ('OBJECT', 'OWNED_RECORD', 'PROJECT', 'PROJECT_NO_MEMBER_RULE', 'PLATFORM', 'ADMIN_SCOPE', 'CONVERSATION_ADMIN', 'ANONYMOUS');
CREATE TYPE @@SCHEMA@@.acs_operation_verb AS ENUM ('VIEW', 'USE', 'EDIT', 'MANAGE', 'ANY');
CREATE TYPE @@SCHEMA@@.acs_role_permission_source AS ENUM ('REGISTRY', 'TRANSLATED');
CREATE TYPE @@SCHEMA@@.acs_override_effect AS ENUM ('GRANT', 'DENY');
CREATE TYPE @@SCHEMA@@.acs_sync_error_source AS ENUM ('TRANSLATION', 'TRIGGER_STATE', 'REVERSE_WRITE');
CREATE TYPE @@SCHEMA@@.acs_evidence_gap_rule AS ENUM ('TIER2_WRITER', 'GAP_RULE', 'AGREEMENT_JOB', 'RESTORE');
"""

ACS_PERMISSION_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_permission (
    code text NOT NULL,
    class @@SCHEMA@@.acs_permission_class NOT NULL,
    parent_code text,
    display_name text NOT NULL,
    bypasses_sharing boolean NOT NULL DEFAULT false,
    retired_at timestamptz,
    successor_code text,
    CONSTRAINT acs_permission_pkey PRIMARY KEY (code),
    CONSTRAINT acs_permission_parent_fkey FOREIGN KEY (parent_code) REFERENCES @@SCHEMA@@.acs_permission (code),
    CONSTRAINT acs_permission_successor_fkey FOREIGN KEY (successor_code) REFERENCES @@SCHEMA@@.acs_permission (code),
    CONSTRAINT acs_permission_code_format CHECK (code ~ '^[a-z][a-z0-9]*(-[a-z0-9]+)*:[a-z][a-z0-9]*(-[a-z0-9]+)*(:[a-z][a-z0-9]*(-[a-z0-9]+)*)?$'),
    CONSTRAINT acs_permission_parent_of_field_code CHECK (parent_code IS NULL OR (split_part(code, ':', 3) <> '' AND code LIKE parent_code || ':%'))
);
"""

ACS_TYPE_RULE_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_type_rule (
    type @@SCHEMA@@.acs_object_type NOT NULL,
    use_implies_view boolean NOT NULL DEFAULT false,
    CONSTRAINT acs_type_rule_pkey PRIMARY KEY (type)
);
"""

ACS_OPERATION_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_operation (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    name text NOT NULL,
    type @@SCHEMA@@.acs_object_type,
    permission_code text NOT NULL,
    verb @@SCHEMA@@.acs_operation_verb,
    CONSTRAINT acs_operation_pkey PRIMARY KEY (id),
    CONSTRAINT acs_operation_type_fkey FOREIGN KEY (type) REFERENCES @@SCHEMA@@.acs_type_rule (type),
    CONSTRAINT acs_operation_permission_fkey FOREIGN KEY (permission_code) REFERENCES @@SCHEMA@@.acs_permission (code),
    CONSTRAINT acs_operation_name_type_unique UNIQUE NULLS NOT DISTINCT (name, type)
);
"""

ACS_ROLE_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_role (
    code text NOT NULL,
    display_name text NOT NULL,
    assign_permission_code text,
    confined boolean NOT NULL DEFAULT false,
    CONSTRAINT acs_role_pkey PRIMARY KEY (code),
    CONSTRAINT acs_role_assign_permission_fkey FOREIGN KEY (assign_permission_code) REFERENCES @@SCHEMA@@.acs_permission (code)
);
"""

ACS_ROLE_PERMISSION_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_role_permission (
    role_code text NOT NULL,
    permission_code text NOT NULL,
    source @@SCHEMA@@.acs_role_permission_source NOT NULL,
    CONSTRAINT acs_role_permission_pkey PRIMARY KEY (role_code, permission_code, source),
    CONSTRAINT acs_role_permission_role_fkey FOREIGN KEY (role_code) REFERENCES @@SCHEMA@@.acs_role (code),
    CONSTRAINT acs_role_permission_permission_fkey FOREIGN KEY (permission_code) REFERENCES @@SCHEMA@@.acs_permission (code)
);
"""

ACS_PROJECT_NAME_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_project_name (
    project_key bigint NOT NULL,
    name text NOT NULL,
    CONSTRAINT acs_project_name_pkey PRIMARY KEY (project_key),
    CONSTRAINT acs_project_name_project_fkey FOREIGN KEY (project_key) REFERENCES @@SCHEMA@@.acs_project (project_key)
);
"""

ACS_ASSIGNMENT_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_assignment (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    subject_id text NOT NULL,
    role_code text NOT NULL,
    project_key bigint,
    grantor_id text NOT NULL,
    granted_at timestamptz NOT NULL,
    CONSTRAINT acs_assignment_pkey PRIMARY KEY (id),
    CONSTRAINT acs_assignment_subject_fkey FOREIGN KEY (subject_id) REFERENCES @@SCHEMA@@.acs_subject (id),
    CONSTRAINT acs_assignment_role_fkey FOREIGN KEY (role_code) REFERENCES @@SCHEMA@@.acs_role (code),
    CONSTRAINT acs_assignment_project_fkey FOREIGN KEY (project_key) REFERENCES @@SCHEMA@@.acs_project (project_key),
    CONSTRAINT acs_assignment_subject_role_project_unique UNIQUE NULLS NOT DISTINCT (subject_id, role_code, project_key)
);
"""

ACS_OVERRIDE_REASON_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_override_reason (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    reason text NOT NULL,
    CONSTRAINT acs_override_reason_pkey PRIMARY KEY (id),
    CONSTRAINT acs_override_reason_not_blank CHECK (btrim(reason) <> '')
);
"""

ACS_OVERRIDE_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_override (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    subject_id text NOT NULL,
    permission_code text NOT NULL,
    effect @@SCHEMA@@.acs_override_effect NOT NULL,
    expires_at timestamptz,
    revoked_at timestamptz,
    reason_id text NOT NULL,
    grantor_id text NOT NULL,
    granted_at timestamptz NOT NULL,
    CONSTRAINT acs_override_pkey PRIMARY KEY (id),
    CONSTRAINT acs_override_subject_fkey FOREIGN KEY (subject_id) REFERENCES @@SCHEMA@@.acs_subject (id),
    CONSTRAINT acs_override_permission_fkey FOREIGN KEY (permission_code) REFERENCES @@SCHEMA@@.acs_permission (code),
    CONSTRAINT acs_override_reason_fkey FOREIGN KEY (reason_id) REFERENCES @@SCHEMA@@.acs_override_reason (id),
    CONSTRAINT acs_override_reason_unique UNIQUE (reason_id)
);
CREATE INDEX acs_override_subject_ix ON @@SCHEMA@@.acs_override (subject_id, permission_code);
"""

ACS_SYNC_ERROR_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_sync_error (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    source @@SCHEMA@@.acs_sync_error_source NOT NULL,
    row_table text NOT NULL,
    row_key text NOT NULL,
    subject_id text,
    error_at timestamptz NOT NULL,
    closed_at timestamptz,
    CONSTRAINT acs_sync_error_pkey PRIMARY KEY (id)
);
"""

ACS_EVIDENCE_GAP_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_evidence_gap (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    rule @@SCHEMA@@.acs_evidence_gap_rule NOT NULL,
    subject_id text,
    row_table text,
    row_key text,
    window_starts_at timestamptz NOT NULL,
    window_ends_at timestamptz,
    alarm_at timestamptz NOT NULL,
    CONSTRAINT acs_evidence_gap_pkey PRIMARY KEY (id)
);
"""

ACS_REGISTRY_REVISION_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

CREATE TABLE @@SCHEMA@@.acs_registry_revision (
    revision bigint NOT NULL,
    synced_at timestamptz NOT NULL,
    CONSTRAINT acs_registry_revision_pkey PRIMARY KEY (revision),
    CONSTRAINT acs_registry_revision_at_least_one CHECK (revision >= 1)
);
CREATE UNIQUE INDEX acs_registry_revision_single_row ON @@SCHEMA@@.acs_registry_revision ((true));
"""

ACS_OBJECT_TYPE_FKEY_SQL = """-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

ALTER TABLE @@SCHEMA@@.acs_object ADD CONSTRAINT acs_object_type_fkey FOREIGN KEY (type) REFERENCES @@SCHEMA@@.acs_type_rule (type);
"""

SOURCES = (
    ACS_ACCESS_ENUM_TYPES_SQL,
    ACS_PERMISSION_SQL,
    ACS_TYPE_RULE_SQL,
    ACS_OPERATION_SQL,
    ACS_ROLE_SQL,
    ACS_ROLE_PERMISSION_SQL,
    ACS_PROJECT_NAME_SQL,
    ACS_ASSIGNMENT_SQL,
    ACS_OVERRIDE_REASON_SQL,
    ACS_OVERRIDE_SQL,
    ACS_SYNC_ERROR_SQL,
    ACS_EVIDENCE_GAP_SQL,
    ACS_REGISTRY_REVISION_SQL,
    ACS_OBJECT_TYPE_FKEY_SQL,
)


def upgrade() -> None:
    for source in SOURCES:
        op.execute(render(source))


def downgrade() -> None:
    schema = configured_schema()
    op.drop_constraint(OBJECT_TYPE_FKEY, "acs_object", schema=schema, type_="foreignkey")
    for table in TABLES:
        op.drop_table(table, schema=schema)
    for enum_type in ENUM_TYPES:
        op.execute(f"DROP TYPE {schema}.{enum_type}")
