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

CREATE TRIGGER acs_history_event_reject_change
BEFORE UPDATE OR DELETE OR TRUNCATE ON @@SCHEMA@@.acs_history_event
FOR EACH STATEMENT EXECUTE FUNCTION @@SCHEMA@@.acs_reject_history_change();
ALTER TABLE @@SCHEMA@@.acs_history_event ENABLE ALWAYS TRIGGER acs_history_event_reject_change;
CREATE TRIGGER acs_history_digest_reject_change
BEFORE UPDATE OR DELETE OR TRUNCATE ON @@SCHEMA@@.acs_history_digest
FOR EACH STATEMENT EXECUTE FUNCTION @@SCHEMA@@.acs_reject_history_change();
ALTER TABLE @@SCHEMA@@.acs_history_digest ENABLE ALWAYS TRIGGER acs_history_digest_reject_change;
CREATE TRIGGER acs_decision_event_reject_change
BEFORE UPDATE OR DELETE OR TRUNCATE ON @@SCHEMA@@.acs_decision_event
FOR EACH STATEMENT EXECUTE FUNCTION @@SCHEMA@@.acs_reject_history_change();
ALTER TABLE @@SCHEMA@@.acs_decision_event ENABLE ALWAYS TRIGGER acs_decision_event_reject_change;
CREATE TRIGGER acs_delegated_use_event_reject_change
BEFORE UPDATE OR DELETE OR TRUNCATE ON @@SCHEMA@@.acs_delegated_use_event
FOR EACH STATEMENT EXECUTE FUNCTION @@SCHEMA@@.acs_reject_history_change();
ALTER TABLE @@SCHEMA@@.acs_delegated_use_event ENABLE ALWAYS TRIGGER acs_delegated_use_event_reject_change;
