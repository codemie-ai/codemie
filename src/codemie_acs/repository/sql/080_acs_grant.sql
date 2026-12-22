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
