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

(SELECT jsonb_build_object('mcp_servers[].arguments', CASE WHEN coalesce('EDIT' = ANY (acs_field_inputs.acs_row_verbs), false) THEN CASE WHEN acs_field_inputs.acs_row_update_0 THEN 'editable' ELSE 'read_only' END ELSE 'hidden' END, 'mcp_servers[].command', CASE WHEN coalesce('EDIT' = ANY (acs_field_inputs.acs_row_verbs), false) THEN CASE WHEN acs_field_inputs.acs_row_update_0 THEN 'editable' ELSE 'read_only' END ELSE 'hidden' END, 'mcp_servers[].config', CASE WHEN coalesce('EDIT' = ANY (acs_field_inputs.acs_row_verbs), false) THEN CASE WHEN acs_field_inputs.acs_row_update_0 THEN 'editable' ELSE 'read_only' END ELSE 'hidden' END, 'mcp_servers[].mcp_connect_url', CASE WHEN coalesce('EDIT' = ANY (acs_field_inputs.acs_row_verbs), false) THEN CASE WHEN acs_field_inputs.acs_row_update_0 THEN 'editable' ELSE 'read_only' END ELSE 'hidden' END, 'system_prompt', CASE WHEN coalesce('EDIT' = ANY (acs_field_inputs.acs_row_verbs), false) THEN CASE WHEN acs_field_inputs.acs_row_update_1 THEN 'editable' ELSE 'read_only' END ELSE 'hidden' END, 'system_prompt_history', CASE WHEN coalesce('EDIT' = ANY (acs_field_inputs.acs_row_verbs), false) THEN CASE WHEN acs_field_inputs.acs_row_update_0 THEN 'editable' ELSE 'read_only' END ELSE 'hidden' END, 'versions[].system_prompt', CASE WHEN coalesce('EDIT' = ANY (acs_field_inputs.acs_row_verbs), false) THEN CASE WHEN acs_field_inputs.acs_row_update_0 THEN 'editable' ELSE 'read_only' END ELSE 'hidden' END) AS acs_row_object 
FROM (SELECT (WITH acs_held_verbs AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= %(acs_decision_time)s)) AS acs_r)
 SELECT CAST(array_agg(DISTINCT acs_p.verb) AS TEXT[]) AS acs_verbs 
FROM (SELECT o.id AS object_id, v.verb AS verb 
FROM acs_object AS o JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = 'MANAGE' 
WHERE o.type = 'ASSISTANT' AND o.owner_id = %(acs_subject)s UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' AND NOT s.external JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'USER' AND g.principal_id = %(acs_subject)s UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_member AS m ON m.project_key = o.project_key AND m.subject_id = %(acs_subject)s JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'PROJECT' UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'EVERYONE' UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_held_verbs JOIN acs_object AS o ON o.type = 'ASSISTANT' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CAST(CAST(acs_held_verbs.any_verb AS TEXT) AS acs_grade) 
WHERE acs_held_verbs.scope_key IS NULL AND NOT acs_held_verbs.denied AND acs_held_verbs.permission_class = 'ADMIN_SCOPE' AND acs_held_verbs.any_type = 'ASSISTANT' UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_held_verbs JOIN acs_object AS o ON o.project_key = acs_held_verbs.scope_key AND o.type = 'ASSISTANT' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CAST(CAST(acs_held_verbs.any_verb AS TEXT) AS acs_grade) 
WHERE NOT acs_held_verbs.denied AND acs_held_verbs.permission_class = 'ADMIN_SCOPE' AND acs_held_verbs.any_type = 'ASSISTANT') AS acs_p 
WHERE acs_p.object_id = acs_page.id) AS acs_row_verbs, (WITH acs_held_operation AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND (pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update' AND op.type = 'ASSISTANT' UNION ALL SELECT opm.parent_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update' AND op.type = 'ASSISTANT') OR pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' OR pm.member_part) LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND (pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update' AND op.type = 'ASSISTANT' UNION ALL SELECT opm.parent_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update' AND op.type = 'ASSISTANT') OR pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' OR pm.member_part) 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= %(acs_decision_time)s)) AS acs_r)
 SELECT coalesce(bool_or((SELECT coalesce(bool_or(acs_held_operation.denied), false) AS coalesce_1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code) IS false AND acs_op.context_key IS NOT NULL AND (acs_op.permission_class = 'OBJECT' AND (SELECT coalesce(bool_or(acs_held_operation.denied), false) AS coalesce_2 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code) IS false AND ((EXISTS (SELECT 1 
FROM (SELECT o.id AS object_id, v.verb AS verb 
FROM acs_object AS o JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = 'MANAGE' 
WHERE o.type = 'ASSISTANT' AND o.owner_id = %(acs_subject)s AND o.id = acs_page.id UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' AND NOT s.external JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'USER' AND g.principal_id = %(acs_subject)s AND o.id = acs_page.id UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_member AS m ON m.project_key = o.project_key AND m.subject_id = %(acs_subject)s JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'PROJECT' AND o.id = acs_page.id UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'EVERYONE' AND o.id = acs_page.id) AS acs_m 
WHERE acs_op.operation_verb = 'ANY' OR CAST(acs_m.verb AS TEXT) = CAST(acs_op.operation_verb AS TEXT))) AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) OR (EXISTS (SELECT 1 
FROM (SELECT o.id AS object_id, v.verb AS verb 
FROM acs_held_operation JOIN acs_object AS o ON o.type = 'ASSISTANT' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CAST(CAST(acs_held_operation.any_verb AS TEXT) AS acs_grade) 
WHERE acs_held_operation.scope_key IS NULL AND NOT acs_held_operation.denied AND acs_held_operation.permission_class = 'ADMIN_SCOPE' AND acs_held_operation.any_type = 'ASSISTANT' AND o.id = acs_page.id UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_held_operation JOIN acs_object AS o ON o.project_key = acs_held_operation.scope_key AND o.type = 'ASSISTANT' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CAST(CAST(acs_held_operation.any_verb AS TEXT) AS acs_grade) 
WHERE NOT acs_held_operation.denied AND acs_held_operation.permission_class = 'ADMIN_SCOPE' AND acs_held_operation.any_type = 'ASSISTANT' AND o.id = acs_page.id) AS acs_m 
WHERE acs_op.operation_verb = 'ANY' OR CAST(acs_m.verb AS TEXT) = CAST(acs_op.operation_verb AS TEXT)))) OR acs_op.permission_class = 'ADMIN_SCOPE' AND acs_op.permission_type = 'ASSISTANT' AND (EXISTS (SELECT 1 
FROM acs_grade_verb AS v 
WHERE v.grade = CAST(CAST(acs_op.permission_verb AS TEXT) AS acs_grade) AND (acs_op.operation_verb = 'ANY' OR CAST(v.verb AS TEXT) = CAST(acs_op.operation_verb AS TEXT)))) AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) OR (acs_op.permission_class = 'ADMIN_SCOPE' AND acs_op.permission_type IS NULL AND acs_op.permission_verb IS NULL OR acs_op.permission_class = 'PROJECT_NO_MEMBER_RULE') AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) OR acs_op.permission_class = 'PROJECT' AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) AND ((EXISTS (SELECT 1 
FROM acs_member AS m 
WHERE m.project_key = acs_op.context_key AND m.subject_id = %(acs_subject)s AND %(acs_subject_type)s = 'USER')) OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.member_part AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) OR (acs_op.permission_class = 'PLATFORM' OR acs_op.permission_class = 'CONVERSATION_ADMIN') AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND acs_held_operation.scope_key IS NULL)) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND acs_held_operation.scope_key IS NULL))) OR acs_op.permission_class = 'ANONYMOUS' AND %(acs_subject_type)s = 'ANONYMOUS' OR %(acs_subject_type)s = 'SYSTEM' AND (EXISTS (SELECT 1 
FROM acs_system_authority AS sa 
WHERE sa.label = %(acs_subject)s AND sa.operation_id = acs_op.id)))), false) AS acs_allowed 
FROM (SELECT op.id AS id, op.permission_code AS permission_code, op.verb AS operation_verb, opm.class AS permission_class, opm.type AS permission_type, opm.verb AS permission_verb, opm.parent_code AS parent_code, (SELECT o.project_key 
FROM acs_object AS o JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE o.type = 'ASSISTANT' AND o.id = acs_page.id) AS context_key 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update' AND op.type = 'ASSISTANT') AS acs_op) AS acs_row_update_0, (WITH acs_held_operation AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND (pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update.system-prompt' AND op.type = 'ASSISTANT' UNION ALL SELECT opm.parent_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update.system-prompt' AND op.type = 'ASSISTANT') OR pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' OR pm.member_part) LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND (pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update.system-prompt' AND op.type = 'ASSISTANT' UNION ALL SELECT opm.parent_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update.system-prompt' AND op.type = 'ASSISTANT') OR pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' OR pm.member_part) 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= %(acs_decision_time)s)) AS acs_r)
 SELECT coalesce(bool_or((SELECT coalesce(bool_or(acs_held_operation.denied), false) AS coalesce_3 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code) IS false AND acs_op.context_key IS NOT NULL AND (acs_op.permission_class = 'OBJECT' AND (SELECT coalesce(bool_or(acs_held_operation.denied), false) AS coalesce_4 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code) IS false AND ((EXISTS (SELECT 1 
FROM (SELECT o.id AS object_id, v.verb AS verb 
FROM acs_object AS o JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = 'MANAGE' 
WHERE o.type = 'ASSISTANT' AND o.owner_id = %(acs_subject)s AND o.id = acs_page.id UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' AND NOT s.external JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'USER' AND g.principal_id = %(acs_subject)s AND o.id = acs_page.id UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_member AS m ON m.project_key = o.project_key AND m.subject_id = %(acs_subject)s JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'PROJECT' AND o.id = acs_page.id UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = g.grade 
WHERE g.principal_kind = 'EVERYONE' AND o.id = acs_page.id) AS acs_m 
WHERE acs_op.operation_verb = 'ANY' OR CAST(acs_m.verb AS TEXT) = CAST(acs_op.operation_verb AS TEXT))) AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) OR (EXISTS (SELECT 1 
FROM (SELECT o.id AS object_id, v.verb AS verb 
FROM acs_held_operation JOIN acs_object AS o ON o.type = 'ASSISTANT' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CAST(CAST(acs_held_operation.any_verb AS TEXT) AS acs_grade) 
WHERE acs_held_operation.scope_key IS NULL AND NOT acs_held_operation.denied AND acs_held_operation.permission_class = 'ADMIN_SCOPE' AND acs_held_operation.any_type = 'ASSISTANT' AND o.id = acs_page.id UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_held_operation JOIN acs_object AS o ON o.project_key = acs_held_operation.scope_key AND o.type = 'ASSISTANT' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL JOIN acs_grade_verb AS v ON v.grade = CAST(CAST(acs_held_operation.any_verb AS TEXT) AS acs_grade) 
WHERE NOT acs_held_operation.denied AND acs_held_operation.permission_class = 'ADMIN_SCOPE' AND acs_held_operation.any_type = 'ASSISTANT' AND o.id = acs_page.id) AS acs_m 
WHERE acs_op.operation_verb = 'ANY' OR CAST(acs_m.verb AS TEXT) = CAST(acs_op.operation_verb AS TEXT)))) OR acs_op.permission_class = 'ADMIN_SCOPE' AND acs_op.permission_type = 'ASSISTANT' AND (EXISTS (SELECT 1 
FROM acs_grade_verb AS v 
WHERE v.grade = CAST(CAST(acs_op.permission_verb AS TEXT) AS acs_grade) AND (acs_op.operation_verb = 'ANY' OR CAST(v.verb AS TEXT) = CAST(acs_op.operation_verb AS TEXT)))) AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) OR (acs_op.permission_class = 'ADMIN_SCOPE' AND acs_op.permission_type IS NULL AND acs_op.permission_verb IS NULL OR acs_op.permission_class = 'PROJECT_NO_MEMBER_RULE') AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) OR acs_op.permission_class = 'PROJECT' AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key))) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) AND ((EXISTS (SELECT 1 
FROM acs_member AS m 
WHERE m.project_key = acs_op.context_key AND m.subject_id = %(acs_subject)s AND %(acs_subject_type)s = 'USER')) OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.member_part AND NOT acs_held_operation.denied AND (acs_held_operation.scope_key IS NULL OR acs_held_operation.scope_key = acs_op.context_key)))) OR (acs_op.permission_class = 'PLATFORM' OR acs_op.permission_class = 'CONVERSATION_ADMIN') AND (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.permission_code AND NOT acs_held_operation.denied AND acs_held_operation.scope_key IS NULL)) AND (acs_op.parent_code IS NULL OR (EXISTS (SELECT 1 
FROM acs_held_operation 
WHERE acs_held_operation.permission_code = acs_op.parent_code AND NOT acs_held_operation.denied AND acs_held_operation.scope_key IS NULL))) OR acs_op.permission_class = 'ANONYMOUS' AND %(acs_subject_type)s = 'ANONYMOUS' OR %(acs_subject_type)s = 'SYSTEM' AND (EXISTS (SELECT 1 
FROM acs_system_authority AS sa 
WHERE sa.label = %(acs_subject)s AND sa.operation_id = acs_op.id)))), false) AS acs_allowed 
FROM (SELECT op.id AS id, op.permission_code AS permission_code, op.verb AS operation_verb, opm.class AS permission_class, opm.type AS permission_type, opm.verb AS permission_verb, opm.parent_code AS parent_code, (SELECT o.project_key 
FROM acs_object AS o JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE o.type = 'ASSISTANT' AND o.id = acs_page.id) AS context_key 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name = 'assistant.update.system-prompt' AND op.type = 'ASSISTANT') AS acs_op) AS acs_row_update_1) AS acs_field_inputs)
