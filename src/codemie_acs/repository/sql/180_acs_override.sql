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
