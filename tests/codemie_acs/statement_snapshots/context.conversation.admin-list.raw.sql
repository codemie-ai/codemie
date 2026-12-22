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

((WITH acs_held_operation AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND (pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'conversation.admin-list' AND op.type IS NULL UNION ALL SELECT opm.parent_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'conversation.admin-list' AND op.type IS NULL) OR pm.member_part) LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND (pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'conversation.admin-list' AND op.type IS NULL UNION ALL SELECT opm.parent_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'conversation.admin-list' AND op.type IS NULL) OR pm.member_part) 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= :acs_decision_time)) AS acs_r)
 SELECT coalesce(bool_or((SELECT coalesce(bool_or(acs_held_operation.denied), false) AS coalesce_1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code) IS false AND ((acs_op.permission_class = 'ADMIN_SCOPE' AND acs_op.permission_type IS NULL AND acs_op.permission_verb IS NULL OR acs_op.permission_class = 'PROJECT_NO_MEMBER_RULE') AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) OR acs_op.permission_class = 'PROJECT' AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) AND ((EXISTS (SELECT 1 
FROM acs_member AS m 
WHERE m.project_key = acs_op.context_key AND m.subject_id = :acs_subject AND :acs_subject_type = 'USER')) OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.member_part AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) OR (acs_op.permission_class = 'PLATFORM' OR acs_op.permission_class = 'CONVERSATION_ADMIN') AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND acs_held_operation.scope_key IS NULL)) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND acs_held_operation.scope_key IS NULL))) OR acs_op.permission_class = 'ANONYMOUS' AND :acs_subject_type = 'ANONYMOUS' OR :acs_subject_type = 'SYSTEM' AND (EXISTS (SELECT 1 
FROM acs_system_authority AS sa 
WHERE sa.label = :acs_subject AND sa.operation_id = acs_op.id)))), false) AS acs_allowed 
FROM (SELECT op.id AS id, op.permission_code AS permission_code, op.verb AS operation_verb, opm.class AS permission_class, opm.type AS permission_type, opm.verb AS permission_verb, opm.parent_code AS parent_code, (SELECT max(p.project_key) AS max_1 
FROM acs_project_name AS pn JOIN acs_project AS p ON p.project_key = pn.project_key AND p.ended_at IS NULL 
WHERE pn.name = :acs_project_name) AS context_key 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'conversation.admin-list' AND op.type IS NULL) AS acs_op))
