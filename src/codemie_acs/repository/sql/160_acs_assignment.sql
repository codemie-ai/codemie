-- Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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
