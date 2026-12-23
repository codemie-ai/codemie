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

WITH acs_held_operation AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND (pm.code IN (SELECT unnest(ARRAY[op.permission_code, opm.parent_code, op.any_permission_code]) AS unnest_1 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('skill.read') AND op.type = 'SKILL') OR pm.member_part OR pm.class = 'ADMIN_SCOPE' AND pm.type = 'SKILL') LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' AND pm.class != 'CONVERSATION_ADMIN' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND (pm.code IN (SELECT unnest(ARRAY[op.permission_code, opm.parent_code, op.any_permission_code]) AS unnest_2 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('skill.read') AND op.type = 'SKILL') OR pm.member_part OR pm.class = 'ADMIN_SCOPE' AND pm.type = 'SKILL') 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= %(acs_decision_time)s)) AS acs_r)
 SELECT acs_access.verbs AS acs_verbs, coalesce(acs_context.context_key IS NOT NULL AND (acs_op.permission_code = ANY (acs_codes.denied)) IS NOT true AND (acs_op.parent_code = ANY (acs_codes.denied)) IS NOT true AND (acs_op.permission_class = 'OBJECT' AND ((acs_op.operation_verb = 'ANY' AND acs_access.shared_verbs IS NOT NULL OR CAST(acs_op.operation_verb AS TEXT) = ANY (acs_access.shared_verbs)) AND acs_op.permission_code = ANY (acs_codes.held) AND (acs_op.parent_code IS NULL OR acs_op.parent_code = ANY (acs_codes.held)) OR acs_op.operation_verb = 'ANY' AND acs_access.any_verbs IS NOT NULL OR CAST(acs_op.operation_verb AS TEXT) = ANY (acs_access.any_verbs)) OR (acs_op.permission_class = 'ADMIN_SCOPE' AND acs_op.permission_type IS NULL AND acs_op.permission_verb IS NULL OR acs_op.permission_class = 'PROJECT_NO_MEMBER_RULE' OR acs_op.permission_class = 'PLATFORM' OR acs_op.permission_class = 'CONVERSATION_ADMIN') AND acs_op.permission_code = ANY (acs_codes.held) AND (acs_op.parent_code IS NULL OR acs_op.parent_code = ANY (acs_codes.held)) OR acs_op.permission_class = 'PROJECT' AND acs_op.permission_code = ANY (acs_codes.held) AND (acs_op.parent_code IS NULL OR acs_op.parent_code = ANY (acs_codes.held)) AND (acs_codes.member_part OR (EXISTS (SELECT 1 
FROM acs_member AS m 
WHERE m.project_key = acs_context.context_key AND m.subject_id = %(acs_subject)s AND %(acs_subject_type)s = 'USER'))) OR acs_op.permission_class = 'ANONYMOUS' AND acs_op.permission_retired_at IS NULL AND %(acs_subject_type)s = 'ANONYMOUS' OR %(acs_subject_type)s = 'SYSTEM' AND (EXISTS (SELECT 1 
FROM acs_system_authority AS sa 
WHERE sa.label = %(acs_subject)s AND sa.operation_id = acs_op.id)) OR acs_op.permission_class = 'ADMIN_SCOPE' AND acs_op.permission_type = 'SKILL' AND acs_op.permission_code = ANY (acs_codes.held) AND CASE WHEN (CAST(CAST(acs_op.permission_verb AS TEXT) AS acs_grade) = 'USE') THEN 'VIEW_USE' ELSE CAST(CAST(acs_op.permission_verb AS TEXT) AS acs_grade) END = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE acs_op.operation_verb = 'ANY' OR CAST(v.verb AS TEXT) = CAST(acs_op.operation_verb AS TEXT))))), false) AS acs_allowed, CAST(acs_context.context_key AS TEXT) AS acs_project_key, pg_current_xact_id_if_assigned() AS acs_xact_id, pg_current_snapshot() AS acs_snapshot 
FROM (SELECT max(o.project_key) AS context_key 
FROM acs_object AS o JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE o.type = 'SKILL' AND o.id = %(acs_object_id)s) AS acs_context JOIN LATERAL (SELECT array_agg(DISTINCT acs_held_operation.permission_code) FILTER (WHERE NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_context.context_key)) AS held, array_agg(DISTINCT acs_held_operation.permission_code) FILTER (WHERE acs_held_operation.denied) AS denied, bool_or(acs_held_operation.member_part AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_context.context_key)) AS member_part 
FROM acs_held_operation) AS acs_codes ON true JOIN (SELECT CAST(array_agg(DISTINCT acs_p.verb) AS TEXT[]) AS verbs, CAST(array_agg(DISTINCT acs_p.verb) FILTER (WHERE NOT acs_p.by_any) AS TEXT[]) AS shared_verbs, CAST(array_agg(DISTINCT acs_p.verb) FILTER (WHERE acs_p.by_any) AS TEXT[]) AS any_verbs 
FROM (SELECT v.verb AS verb, false AS by_any 
FROM acs_object AS o JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = 'MANAGE' 
WHERE o.type = 'SKILL' AND o.owner_id = %(acs_subject)s AND o.id = %(acs_object_id)s UNION ALL SELECT v.verb AS verb, false AS by_any 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'SKILL' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' AND NOT s.external JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CASE WHEN (g.grade = 'USE') THEN 'VIEW_USE' ELSE g.grade END 
WHERE g.principal_kind = 'USER' AND g.principal_id = %(acs_subject)s AND o.id = %(acs_object_id)s UNION ALL SELECT v.verb AS verb, false AS by_any 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'SKILL' JOIN acs_member AS m ON m.project_key = o.project_key AND m.subject_id = %(acs_subject)s JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CASE WHEN (g.grade = 'USE') THEN 'VIEW_USE' ELSE g.grade END 
WHERE g.principal_kind = 'PROJECT' AND o.id = %(acs_object_id)s UNION ALL SELECT v.verb AS verb, false AS by_any 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'SKILL' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CASE WHEN (g.grade = 'USE') THEN 'VIEW_USE' ELSE g.grade END 
WHERE g.principal_kind = 'EVERYONE' AND o.id = %(acs_object_id)s UNION ALL SELECT v.verb AS verb, true AS by_any 
FROM acs_object AS o JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_held_operation ON (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = o.project_key) AND NOT acs_held_operation.denied AND acs_held_operation.permission_class = 'ADMIN_SCOPE' AND acs_held_operation.any_type = 'SKILL' JOIN acs_grade_verb AS v ON v.grade = CASE WHEN (CAST(CAST(acs_held_operation.any_verb AS TEXT) AS acs_grade) = 'USE') THEN 'VIEW_USE' ELSE CAST(CAST(acs_held_operation.any_verb AS TEXT) AS acs_grade) END 
WHERE o.type = 'SKILL' AND o.id = %(acs_object_id)s) AS acs_p) AS acs_access ON true LEFT OUTER JOIN (SELECT op.id AS id, op.name AS name, op.permission_code AS permission_code, op.any_permission_code AS any_permission_code, op.verb AS operation_verb, opm.class AS permission_class, opm.type AS permission_type, opm.verb AS permission_verb, opm.parent_code AS parent_code, opm.retired_at AS permission_retired_at 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('skill.read') AND op.type = 'SKILL') AS acs_op ON true
