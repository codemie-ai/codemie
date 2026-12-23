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

((WITH acs_held AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' AND pm.class != 'CONVERSATION_ADMIN' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= :acs_decision_time)) AS acs_r)
 SELECT EXISTS (SELECT acs_held.scope_key 
FROM acs_held 
WHERE NOT acs_held.denied AND acs_held.permission_class = 'ADMIN_SCOPE' AND acs_held.any_type = 'ASSISTANT' AND CAST(CAST(acs_held.any_verb AS TEXT) AS acs_grade) = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE (SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') = 'ANY' OR CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') AS TEXT)))) AND acs_held.scope_key IS NULL) AS acs_platform_any) AND (WITH acs_held_list_operation AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' AND pm.class != 'CONVERSATION_ADMIN' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= :acs_decision_time)) AS acs_r)
 SELECT coalesce(bool_or(acs_held_list_operation.denied), false) IS false AS acs_list_operation_not_denied 
FROM acs_held_list_operation) AND acs_page.id IN (SELECT o.id AS object_id 
FROM acs_object AS o JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE o.type = 'ASSISTANT') OR NOT (WITH acs_held AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' AND pm.class != 'CONVERSATION_ADMIN' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= :acs_decision_time)) AS acs_r)
 SELECT EXISTS (SELECT acs_held.scope_key 
FROM acs_held 
WHERE NOT acs_held.denied AND acs_held.permission_class = 'ADMIN_SCOPE' AND acs_held.any_type = 'ASSISTANT' AND CAST(CAST(acs_held.any_verb AS TEXT) AS acs_grade) = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE (SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') = 'ANY' OR CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') AS TEXT)))) AND acs_held.scope_key IS NULL) AS acs_platform_any) AND (WITH acs_held_list_operation AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' AND pm.class != 'CONVERSATION_ADMIN' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= :acs_decision_time)) AS acs_r)
 SELECT coalesce(bool_or(acs_held_list_operation.denied), false) IS false AS acs_list_operation_not_denied 
FROM acs_held_list_operation) AND acs_page.id IN (WITH acs_held AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' AND pm.class != 'CONVERSATION_ADMIN' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND pm.class = 'ADMIN_SCOPE' AND pm.type = 'ASSISTANT' 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= :acs_decision_time)) AS acs_r), 
acs_held_list_operation AS MATERIALIZED 
(SELECT acs_r.permission_code AS permission_code, acs_r.permission_class AS permission_class, acs_r.any_type AS any_type, acs_r.any_verb AS any_verb, acs_r.member_part AS member_part, acs_r.source_id AS source_id, acs_r.scope_key AS scope_key, acs_r.grantor_id AS grantor_id, acs_r.granted_at AS granted_at, acs_r.expires_at AS expires_at, acs_r.deny AS deny, acs_r.reason_id AS reason_id, bool_or(acs_r.deny) OVER (PARTITION BY acs_r.permission_code) AS denied 
FROM (SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, a.role_code AS source_id, a.project_key AS scope_key, a.grantor_id AS grantor_id, a.granted_at AS granted_at, NULL AS expires_at, false AS deny, NULL AS reason_id 
FROM acs_assignment AS a JOIN acs_subject AS s ON s.id = a.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN (SELECT DISTINCT rp.role_code AS role_code, rp.permission_code AS permission_code 
FROM acs_role_permission AS rp) AS acs_rp ON acs_rp.role_code = a.role_code JOIN acs_permission AS pm ON pm.code = acs_rp.permission_code AND pm.retired_at IS NULL AND pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') LEFT OUTER JOIN acs_project AS p ON p.project_key = a.project_key AND p.ended_at IS NULL 
WHERE a.project_key IS NULL OR p.project_key IS NOT NULL AND pm.class != 'PLATFORM' AND pm.class != 'CONVERSATION_ADMIN' UNION ALL SELECT pm.code AS permission_code, pm.class AS permission_class, pm.type AS any_type, pm.verb AS any_verb, pm.member_part AS member_part, ov.id AS source_id, NULL AS scope_key, ov.grantor_id AS grantor_id, ov.granted_at AS granted_at, ov.expires_at AS expires_at, ov.effect = 'DENY' AS deny, ov.reason_id AS reason_id 
FROM acs_override AS ov JOIN acs_subject AS s ON s.id = ov.subject_id AND s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_permission AS pm ON pm.code = ov.permission_code AND pm.retired_at IS NULL AND pm.code IN (SELECT op.permission_code 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') 
WHERE ov.revoked_at IS NULL AND (ov.expires_at IS NULL OR ov.expires_at >= :acs_decision_time)) AS acs_r)
 SELECT o.id AS object_id 
FROM acs_object AS o JOIN acs_subject AS s ON s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE o.type = 'ASSISTANT' AND o.owner_id = :acs_subject AND 'MANAGE' = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE (SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') = 'ANY' OR CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') AS TEXT)))) AND ((SELECT EXISTS (SELECT 1 
FROM acs_held_list_operation 
WHERE acs_held_list_operation.scope_key IS NULL AND NOT acs_held_list_operation.denied) AS acs_list_operation_held) OR (EXISTS (SELECT 1 
FROM acs_held_list_operation 
WHERE acs_held_list_operation.scope_key = o.project_key AND NOT acs_held_list_operation.denied))) UNION ALL SELECT o.id AS object_id 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_subject AS s ON s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' AND NOT s.external JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE g.principal_kind = 'USER' AND g.principal_id = :acs_subject AND g.grade = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE (SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') = 'ANY' OR CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') AS TEXT)))) AND ((SELECT EXISTS (SELECT 1 
FROM acs_held_list_operation 
WHERE acs_held_list_operation.scope_key IS NULL AND NOT acs_held_list_operation.denied) AS acs_list_operation_held) OR (EXISTS (SELECT 1 
FROM acs_held_list_operation 
WHERE acs_held_list_operation.scope_key = o.project_key AND NOT acs_held_list_operation.denied))) UNION ALL SELECT o.id AS object_id 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_member AS m ON m.project_key = o.project_key AND m.subject_id = :acs_subject JOIN acs_subject AS s ON s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE g.principal_kind = 'PROJECT' AND (m.project_key NOT IN (SELECT acs_held.scope_key 
FROM acs_held 
WHERE NOT acs_held.denied AND acs_held.permission_class = 'ADMIN_SCOPE' AND acs_held.any_type = 'ASSISTANT' AND CAST(CAST(acs_held.any_verb AS TEXT) AS acs_grade) = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE (SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') = 'ANY' OR CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') AS TEXT)))) AND acs_held.scope_key IS NOT NULL)) AND g.grade = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE (SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') = 'ANY' OR CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') AS TEXT)))) AND ((SELECT EXISTS (SELECT 1 
FROM acs_held_list_operation 
WHERE acs_held_list_operation.scope_key IS NULL AND NOT acs_held_list_operation.denied) AS acs_list_operation_held) OR (EXISTS (SELECT 1 
FROM acs_held_list_operation 
WHERE acs_held_list_operation.scope_key = o.project_key AND NOT acs_held_list_operation.denied))) UNION ALL SELECT o.id AS object_id 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'ASSISTANT' JOIN acs_subject AS s ON s.id = :acs_subject AND s.active AND :acs_subject_type = 'USER' JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE g.principal_kind = 'EVERYONE' AND g.grade = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE (SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') = 'ANY' OR CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') AS TEXT)))) AND ((SELECT EXISTS (SELECT 1 
FROM acs_held_list_operation 
WHERE acs_held_list_operation.scope_key IS NULL AND NOT acs_held_list_operation.denied) AS acs_list_operation_held) OR (EXISTS (SELECT 1 
FROM acs_held_list_operation 
WHERE acs_held_list_operation.scope_key = o.project_key AND NOT acs_held_list_operation.denied))) UNION ALL SELECT o.id AS object_id 
FROM acs_object AS o JOIN acs_project AS p ON p.project_key = o.project_key AND p.ended_at IS NULL 
WHERE o.type = 'ASSISTANT' AND o.project_key IN (SELECT acs_held.scope_key 
FROM acs_held 
WHERE NOT acs_held.denied AND acs_held.permission_class = 'ADMIN_SCOPE' AND acs_held.any_type = 'ASSISTANT' AND CAST(CAST(acs_held.any_verb AS TEXT) AS acs_grade) = ANY (array((SELECT v.grade 
FROM acs_grade_verb AS v 
WHERE (SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') = 'ANY' OR CAST(v.verb AS TEXT) = CAST((SELECT op.verb AS operation_verb 
FROM acs_operation AS op JOIN acs_permission AS opm ON opm.code = op.permission_code 
WHERE op.name IN ('assistant.list') AND op.type = 'ASSISTANT') AS TEXT)))) AND acs_held.scope_key IS NOT NULL)))
