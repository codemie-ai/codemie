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

CREATE TABLE @@SCHEMA@@.acs_system_authority (
    label text NOT NULL,
    operation_id text NOT NULL,
    CONSTRAINT acs_system_authority_pkey PRIMARY KEY (label, operation_id),
    CONSTRAINT acs_system_authority_operation_fkey FOREIGN KEY (operation_id) REFERENCES @@SCHEMA@@.acs_operation (id)
);
