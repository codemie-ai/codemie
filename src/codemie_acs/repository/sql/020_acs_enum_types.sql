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

CREATE TYPE @@SCHEMA@@.acs_grade AS ENUM ('VIEW', 'USE', 'VIEW_USE', 'EDIT', 'MANAGE');
CREATE TYPE @@SCHEMA@@.acs_verb AS ENUM ('VIEW', 'USE', 'EDIT', 'MANAGE');
CREATE TYPE @@SCHEMA@@.acs_principal_kind AS ENUM ('USER', 'PROJECT', 'EVERYONE');
CREATE TYPE @@SCHEMA@@.acs_object_type AS ENUM ('ASSISTANT', 'DATA_SOURCE', 'WORKFLOW', 'INTEGRATION', 'SKILL', 'CONVERSATION', 'HOSTED_APPLICATION');
