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

CREATE CONSTRAINT TRIGGER acs_assignment_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_assignment
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();

CREATE CONSTRAINT TRIGGER acs_assignment_gap_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_assignment
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NOT NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history('gap');
