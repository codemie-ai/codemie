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

CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_insert_history_event(
    event_type text,
    table_name text,
    row_key text,
    previous_image jsonb,
    new_image jsonb,
    detail jsonb
) RETURNS void
LANGUAGE sql
VOLATILE
AS $$
    INSERT INTO @@SCHEMA@@.acs_history_event (
        event_type,
        table_name,
        row_key,
        occurred_at,
        xact_id,
        actor_id,
        subject_id,
        correlation_id,
        channel,
        reason_id,
        origin,
        epoch,
        previous_image,
        new_image,
        detail
    ) VALUES (
        acs_insert_history_event.event_type,
        acs_insert_history_event.table_name,
        acs_insert_history_event.row_key,
        clock_timestamp(),
        pg_current_xact_id(),
        NULLIF(current_setting('acs.actor_id', true), ''),
        NULLIF(current_setting('acs.subject_id', true), ''),
        NULLIF(current_setting('acs.correlation_id', true), ''),
        NULLIF(current_setting('acs.channel', true), ''),
        NULLIF(current_setting('acs.reason', true), ''),
        NULLIF(current_setting('acs.origin', true), ''),
        NULLIF(current_setting('acs.epoch', true), '')::bigint,
        acs_insert_history_event.previous_image,
        acs_insert_history_event.new_image,
        acs_insert_history_event.detail
    )
$$;
