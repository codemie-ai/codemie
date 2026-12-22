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

CREATE TABLE @@SCHEMA@@.acs_registry_revision (
    revision bigint NOT NULL,
    synced_at timestamptz NOT NULL,
    CONSTRAINT acs_registry_revision_pkey PRIMARY KEY (revision),
    CONSTRAINT acs_registry_revision_at_least_one CHECK (revision >= 1)
);
CREATE UNIQUE INDEX acs_registry_revision_single_row ON @@SCHEMA@@.acs_registry_revision ((true));
