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

CREATE TABLE @@SCHEMA@@.acs_member (
    subject_id text NOT NULL,
    project_key bigint NOT NULL,
    CONSTRAINT acs_member_pkey PRIMARY KEY (subject_id, project_key),
    CONSTRAINT acs_member_subject_fkey FOREIGN KEY (subject_id) REFERENCES @@SCHEMA@@.acs_subject (id),
    CONSTRAINT acs_member_project_fkey FOREIGN KEY (project_key) REFERENCES @@SCHEMA@@.acs_project (project_key)
);
CREATE INDEX acs_member_project_ix ON @@SCHEMA@@.acs_member (project_key, subject_id);
