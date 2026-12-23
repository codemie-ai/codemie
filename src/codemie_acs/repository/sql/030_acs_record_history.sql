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

CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_missing_history_setting() RETURNS text
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    setting_name text;
BEGIN
    FOREACH setting_name IN ARRAY ARRAY['acs.actor_id', 'acs.subject_id', 'acs.correlation_id', 'acs.channel'] LOOP
        IF NULLIF(current_setting(setting_name, true), '') IS NULL THEN
            RETURN setting_name;
        END IF;
    END LOOP;
    RETURN NULL;
END
$$;

CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_record_evidence_gap(table_name text, row_key text, row_image jsonb)
RETURNS void
LANGUAGE plpgsql
AS $$
DECLARE
    gap_at timestamptz := clock_timestamp();
    gap_subject text := CASE table_name
        WHEN 'acs_subject' THEN row_key
        WHEN 'acs_member' THEN row_key::jsonb ->> 0
        WHEN 'acs_assignment' THEN row_image ->> 'subject_id'
    END;
BEGIN
    INSERT INTO @@SCHEMA@@.acs_evidence_gap (rule, subject_id, row_table, row_key, window_starts_at, alarm_at)
    VALUES ('GAP_RULE', gap_subject, table_name, row_key, gap_at, gap_at);
    RAISE WARNING 'acs_evidence_gap: table=%, key=%, domain=acs', table_name, row_key;
END
$$;

CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_record_history() RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    history_table text := TG_TABLE_NAME;
    gap_path boolean := TG_NARGS > 0 AND TG_ARGV[0] = 'gap';
    current_mode text;
    missing_setting text;
    previous_image jsonb;
    new_image jsonb;
    row_image jsonb;
    change_key text;
    reason text;
    revoking boolean;
    event_type text;
BEGIN
    IF TG_OP = 'UPDATE' AND OLD IS NOT DISTINCT FROM NEW THEN
        RETURN NULL;
    END IF;

    SELECT m.mode INTO current_mode FROM @@SCHEMA@@.acs_mode m WHERE m.sync_started_at IS NOT NULL;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    previous_image := CASE WHEN TG_OP = 'INSERT' THEN NULL ELSE to_jsonb(OLD) END;
    new_image := CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE to_jsonb(NEW) END;
    row_image := COALESCE(new_image, previous_image);
    change_key := @@SCHEMA@@.acs_build_row_key(history_table, row_image);

    missing_setting := @@SCHEMA@@.acs_missing_history_setting();
    IF missing_setting IS NOT NULL THEN
        IF gap_path OR (current_mode IN ('legacy', 'shadow') AND history_table <> 'acs_override') THEN
            PERFORM @@SCHEMA@@.acs_record_evidence_gap(history_table, change_key, row_image);
            RETURN NULL;
        END IF;
        RAISE EXCEPTION 'acs_record_history refuses a change of % without %', history_table, missing_setting;
    END IF;

    IF history_table = 'acs_override' THEN
        reason := NULLIF(current_setting('acs.reason', true), '');
        revoking := TG_OP = 'UPDATE' AND NEW.revoked_at IS NOT NULL AND NEW.revoked_at IS DISTINCT FROM OLD.revoked_at;
        IF TG_OP = 'INSERT' AND reason IS DISTINCT FROM NEW.reason_id THEN
            RAISE EXCEPTION 'acs_record_history refuses override % created with acs.reason %, not its reason_id %',
                NEW.id, reason, NEW.reason_id;
        END IF;
        IF revoking AND reason IS NULL THEN
            RAISE EXCEPTION 'acs_record_history refuses override % revoked without acs.reason', NEW.id;
        END IF;
    END IF;

    event_type := substr(history_table, 5) || CASE TG_OP
        WHEN 'INSERT' THEN '.created'
        WHEN 'UPDATE' THEN '.changed'
        ELSE '.deleted'
    END;
    IF TG_OP = 'UPDATE' THEN
        CASE history_table
            WHEN 'acs_project' THEN
                IF OLD.ended_at IS NULL AND NEW.ended_at IS NOT NULL THEN
                    event_type := 'project.ended';
                END IF;
            WHEN 'acs_subject' THEN
                IF OLD.active <> NEW.active THEN
                    event_type := CASE WHEN NEW.active THEN 'subject.activated' ELSE 'subject.deactivated' END;
                END IF;
            WHEN 'acs_object' THEN
                IF OLD.owner_id IS DISTINCT FROM NEW.owner_id THEN
                    event_type := 'object.owner_changed';
                END IF;
            WHEN 'acs_grant' THEN
                IF OLD.grade <> NEW.grade THEN
                    event_type := 'grant.grade_changed';
                END IF;
            WHEN 'acs_override' THEN
                IF revoking THEN
                    event_type := 'override.revoked';
                END IF;
            ELSE
                NULL;
        END CASE;
    ELSIF TG_OP = 'DELETE' AND history_table = 'acs_grant' THEN
        event_type := 'grant.revoked';
    END IF;

    IF gap_path THEN
        BEGIN
            PERFORM @@SCHEMA@@.acs_insert_history_event(
                event_type, history_table, change_key, previous_image, new_image, NULL
            );
        EXCEPTION WHEN OTHERS THEN
            PERFORM @@SCHEMA@@.acs_record_evidence_gap(history_table, change_key, row_image);
        END;
    ELSE
        PERFORM @@SCHEMA@@.acs_insert_history_event(
            event_type, history_table, change_key, previous_image, new_image, NULL
        );
    END IF;
    RETURN NULL;
END;
$$;
