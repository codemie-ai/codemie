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

CREATE TABLE @@SCHEMA@@.acs_evidence_gap (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    rule @@SCHEMA@@.acs_evidence_gap_rule NOT NULL,
    subject_id text,
    row_table text,
    row_key text,
    window_starts_at timestamptz NOT NULL,
    window_ends_at timestamptz,
    alarm_at timestamptz NOT NULL,
    CONSTRAINT acs_evidence_gap_pkey PRIMARY KEY (id)
);
