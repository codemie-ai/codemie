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
