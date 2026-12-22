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

CREATE TYPE @@SCHEMA@@.acs_permission_class AS ENUM ('OBJECT', 'OWNED_RECORD', 'PROJECT', 'PROJECT_NO_MEMBER_RULE', 'PLATFORM', 'ADMIN_SCOPE', 'CONVERSATION_ADMIN', 'ANONYMOUS');
CREATE TYPE @@SCHEMA@@.acs_operation_verb AS ENUM ('VIEW', 'USE', 'EDIT', 'MANAGE', 'ANY');
CREATE TYPE @@SCHEMA@@.acs_role_permission_source AS ENUM ('REGISTRY', 'TRANSLATED');
CREATE TYPE @@SCHEMA@@.acs_override_effect AS ENUM ('GRANT', 'DENY');
CREATE TYPE @@SCHEMA@@.acs_sync_error_source AS ENUM ('TRANSLATION', 'TRIGGER_STATE', 'REVERSE_WRITE');
CREATE TYPE @@SCHEMA@@.acs_evidence_gap_rule AS ENUM ('TIER2_WRITER', 'GAP_RULE', 'AGREEMENT_JOB', 'RESTORE');
