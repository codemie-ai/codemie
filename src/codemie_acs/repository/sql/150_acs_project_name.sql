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

CREATE TABLE @@SCHEMA@@.acs_project_name (
    project_key bigint NOT NULL,
    name text NOT NULL,
    CONSTRAINT acs_project_name_pkey PRIMARY KEY (project_key),
    CONSTRAINT acs_project_name_project_fkey FOREIGN KEY (project_key) REFERENCES @@SCHEMA@@.acs_project (project_key)
);
