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
