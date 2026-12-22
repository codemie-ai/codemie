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
