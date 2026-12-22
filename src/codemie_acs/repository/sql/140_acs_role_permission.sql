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

CREATE TABLE @@SCHEMA@@.acs_role_permission (
    role_code text NOT NULL,
    permission_code text NOT NULL,
    source @@SCHEMA@@.acs_role_permission_source NOT NULL,
    CONSTRAINT acs_role_permission_pkey PRIMARY KEY (role_code, permission_code, source),
    CONSTRAINT acs_role_permission_role_fkey FOREIGN KEY (role_code) REFERENCES @@SCHEMA@@.acs_role (code),
    CONSTRAINT acs_role_permission_permission_fkey FOREIGN KEY (permission_code) REFERENCES @@SCHEMA@@.acs_permission (code)
);
