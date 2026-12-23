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

CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_write_event(event_type text, row_key text, detail jsonb) RETURNS void
LANGUAGE plpgsql
VOLATILE
AS $$
BEGIN
    IF acs_write_event.event_type NOT IN (
        'cutover.started',
        'share_link.invalidated',
        'agreement.difference_found',
        'sync_error.repaired',
        'trigger.repaired',
        'partition.removed',
        'database.restored',
        'override_reason.erased',
        'project_name.erased'
    ) THEN
        RAISE EXCEPTION 'acs_write_event refuses the event type %, which is not a written event type',
            acs_write_event.event_type
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    IF acs_write_event.row_key IS NULL AND acs_write_event.event_type = 'share_link.invalidated' THEN
        RAISE EXCEPTION 'acs_write_event refuses the event type % without a row key', acs_write_event.event_type
            USING ERRCODE = 'invalid_parameter_value';
    END IF;
    INSERT INTO @@SCHEMA@@.acs_history_staging (event_type, row_key, detail)
    VALUES (acs_write_event.event_type, acs_write_event.row_key, acs_write_event.detail);
END
$$;

CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_publish_staged_event() RETURNS trigger
LANGUAGE plpgsql
VOLATILE
AS $$
BEGIN
    PERFORM @@SCHEMA@@.acs_insert_history_event(NEW.event_type, NULL, NEW.row_key, NULL, NULL, NEW.detail);
    DELETE FROM @@SCHEMA@@.acs_history_staging WHERE staging_id = NEW.staging_id;
    RETURN NULL;
END
$$;
