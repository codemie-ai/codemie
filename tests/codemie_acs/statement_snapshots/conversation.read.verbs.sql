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

(SELECT CAST(array_agg(DISTINCT acs_p.verb) AS TEXT[]) AS acs_verbs 
FROM (SELECT o.id AS object_id, v.verb AS verb 
FROM acs_object AS o JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_grade_verb AS v ON v.grade = 'MANAGE' 
WHERE o.type = 'CONVERSATION' AND o.owner_id = %(acs_subject)s AND o.id = %(acs_object_id)s UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'CONVERSATION' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' AND NOT s.external JOIN acs_grade_verb AS v ON v.grade = CASE WHEN (g.grade = 'USE') THEN 'VIEW_USE' ELSE g.grade END 
WHERE g.principal_kind = 'USER' AND g.principal_id = %(acs_subject)s AND o.id = %(acs_object_id)s UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'CONVERSATION' JOIN acs_member AS m ON m.project_key = o.project_key AND m.subject_id = %(acs_subject)s JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_grade_verb AS v ON v.grade = CASE WHEN (g.grade = 'USE') THEN 'VIEW_USE' ELSE g.grade END 
WHERE g.principal_kind = 'PROJECT' AND o.id = %(acs_object_id)s UNION ALL SELECT o.id AS object_id, v.verb AS verb 
FROM acs_grant AS g JOIN acs_object AS o ON o.type = g.object_type AND o.id = g.object_id AND o.type = 'CONVERSATION' JOIN acs_subject AS s ON s.id = %(acs_subject)s AND s.active AND %(acs_subject_type)s = 'USER' JOIN acs_grade_verb AS v ON v.grade = CASE WHEN (g.grade = 'USE') THEN 'VIEW_USE' ELSE g.grade END 
WHERE g.principal_kind = 'EVERYONE' AND o.id = %(acs_object_id)s) AS acs_p)
