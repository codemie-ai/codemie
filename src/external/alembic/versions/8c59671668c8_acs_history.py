# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""acs_history: the event, staging, digest, decision, delegated-use and writer session tables, the writer column of the history tables, the writer columns of acs_evidence_gap, the name index of acs_project_name, and the functions and triggers that record history and refuse its change (EPMCDME-18027)

Revision ID: 8c59671668c8
Revises: a7d3c5e19b24
Create Date: 2026-12-21 10:00:00.000000
"""

from typing import Sequence, Union

from alembic import op

from codemie_acs.repository.schema_sql import render

revision: str = "8c59671668c8"
down_revision: Union[str, None] = "a7d3c5e19b24"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LOCK_TIMEOUT_SQL = "SET LOCAL lock_timeout = '5s'"

ACS_WRITER_TYPE_SQL = "CREATE TYPE @@SCHEMA@@.acs_writer AS ENUM ('TRANSLATOR', 'WRITE_SERVICE', 'REGISTRY_SYNC')"
ACS_WRITER_COLUMN_SQL = "ALTER TABLE @@SCHEMA@@.{table} ADD COLUMN writer @@SCHEMA@@.acs_writer"
RENAME_GAP_RULE_SQL = "ALTER TYPE @@SCHEMA@@.acs_evidence_gap_rule RENAME VALUE 'TIER2_WRITER' TO 'DECISION_LOG_WRITER'"
RESTORE_GAP_RULE_SQL = (
    "ALTER TYPE @@SCHEMA@@.acs_evidence_gap_rule RENAME VALUE 'DECISION_LOG_WRITER' TO 'TIER2_WRITER'"
)
ACS_PROJECT_NAME_INDEX_SQL = "CREATE INDEX acs_project_name_name_ix ON @@SCHEMA@@.acs_project_name (name, project_key)"

ACS_HISTORY_EVENT_SQL = """CREATE TABLE @@SCHEMA@@.acs_history_event (
    event_id text NOT NULL DEFAULT gen_random_uuid()::text,
    event_type text NOT NULL,
    table_name text,
    row_key text,
    occurred_at timestamptz NOT NULL,
    xact_id xid8 NOT NULL,
    actor_id text,
    subject_id text,
    correlation_id text,
    channel text,
    reason_id text,
    origin text,
    epoch bigint,
    previous_image jsonb,
    new_image jsonb,
    detail jsonb,
    CONSTRAINT acs_history_event_pkey PRIMARY KEY (event_id)
);
CREATE UNIQUE INDEX acs_history_event_share_link_row_key ON @@SCHEMA@@.acs_history_event (row_key) WHERE event_type = 'share_link.invalidated';
CREATE INDEX acs_history_event_xact_id ON @@SCHEMA@@.acs_history_event (xact_id);
"""

ACS_HISTORY_STAGING_SQL = """CREATE TABLE @@SCHEMA@@.acs_history_staging (
    staging_id text NOT NULL DEFAULT gen_random_uuid()::text,
    event_type text NOT NULL,
    row_key text,
    detail jsonb,
    CONSTRAINT acs_history_staging_pkey PRIMARY KEY (staging_id)
);
"""

ACS_HISTORY_DIGEST_SQL = """CREATE TABLE @@SCHEMA@@.acs_history_digest (
    digest_id bigint GENERATED ALWAYS AS IDENTITY,
    chain text NOT NULL,
    snapshot pg_snapshot NOT NULL,
    previous_digest text NOT NULL,
    digest text NOT NULL,
    row_count bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT acs_history_digest_pkey PRIMARY KEY (digest_id),
    CONSTRAINT acs_history_digest_chain_previous_digest_key UNIQUE (chain, previous_digest)
);
"""

ACS_DECISION_EVENT_SQL = """CREATE TABLE @@SCHEMA@@.acs_decision_event (
    event_id text NOT NULL,
    event_type text NOT NULL,
    occurred_at timestamptz NOT NULL,
    caller_id text,
    subject_id text,
    subject_type text,
    channel text,
    correlation_id text,
    object_type text,
    operation text,
    permission text,
    object_id text,
    project_key text,
    mode text,
    epoch bigint,
    rule_revision text,
    xact_id xid8,
    snapshot pg_snapshot,
    legacy_verdict text,
    native_verdict text,
    difference_class text,
    credential_source text,
    cause text,
    writer_xact_id xid8 NOT NULL DEFAULT pg_current_xact_id(),
    known_difference_id text,
    provenance jsonb,
    legacy_input_loaded_at jsonb,
    list_filters jsonb,
    compared_number integer,
    container_id text,
    CONSTRAINT acs_decision_event_pkey PRIMARY KEY (occurred_at, event_id)
) PARTITION BY RANGE (occurred_at);
CREATE INDEX acs_decision_event_writer_xact_id ON @@SCHEMA@@.acs_decision_event (writer_xact_id);
"""

ACS_DELEGATED_USE_EVENT_SQL = """CREATE TABLE @@SCHEMA@@.acs_delegated_use_event (
    event_id text NOT NULL,
    event_type text NOT NULL,
    occurred_at timestamptz NOT NULL,
    caller_id text,
    subject_id text,
    subject_type text,
    channel text,
    correlation_id text,
    object_type text,
    operation text,
    permission text,
    object_id text,
    project_key text,
    mode text,
    epoch bigint,
    rule_revision text,
    xact_id xid8,
    snapshot pg_snapshot,
    legacy_verdict text,
    native_verdict text,
    difference_class text,
    credential_source text,
    cause text,
    writer_xact_id xid8 NOT NULL DEFAULT pg_current_xact_id(),
    execution_type text,
    execution_id text,
    dependency_type text,
    dependency_id text,
    row_scope text,
    custody text,
    represented_identity_id text,
    actor_id text,
    principal_type text,
    credential_owner_id text,
    system_authority text,
    delegation_source text,
    propagated_attributes jsonb,
    CONSTRAINT acs_delegated_use_event_pkey PRIMARY KEY (occurred_at, event_id)
) PARTITION BY RANGE (occurred_at);
CREATE INDEX acs_delegated_use_event_writer_xact_id ON @@SCHEMA@@.acs_delegated_use_event (writer_xact_id);
"""

ACS_WRITER_SESSION_SQL = """CREATE TABLE @@SCHEMA@@.acs_writer_session (
    id text NOT NULL DEFAULT gen_random_uuid()::text,
    started_at timestamptz NOT NULL,
    rule_revision text NOT NULL,
    last_flush_at timestamptz NOT NULL,
    last_seen_at timestamptz NOT NULL,
    stopped_at timestamptz,
    CONSTRAINT acs_writer_session_pkey PRIMARY KEY (id)
);
"""

ACS_EVIDENCE_GAP_COLUMNS_SQL = """ALTER TABLE @@SCHEMA@@.acs_evidence_gap
    ADD COLUMN writer_session_id text,
    ADD COLUMN missed_count bigint,
    ADD COLUMN metric_sent_at timestamptz,
    ADD CONSTRAINT acs_evidence_gap_writer_session_fkey FOREIGN KEY (writer_session_id) REFERENCES @@SCHEMA@@.acs_writer_session (id);
"""

ACS_BUILD_ROW_KEY_SQL = """CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_build_row_key(table_name text, "row" jsonb) RETURNS text
LANGUAGE sql
STABLE
AS $$
    SELECT CASE count(*)
        WHEN 0 THEN '[]'
        WHEN 1 THEN max("row" ->> key_column.attname::text)
        ELSE jsonb_agg("row" -> key_column.attname::text ORDER BY key_column.position)::text
    END
    FROM (
        SELECT a.attname, k.position
        FROM pg_catalog.pg_index i
        CROSS JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY AS k(attnum, position)
        JOIN pg_catalog.pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
        WHERE i.indrelid = to_regclass('@@SCHEMA@@.' || quote_ident(table_name)) AND i.indisprimary
    ) AS key_column
$$;
"""

ACS_INSERT_HISTORY_EVENT_SQL = """CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_insert_history_event(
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
"""

ACS_RECORD_HISTORY_SQL = """CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_missing_history_setting() RETURNS text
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
"""

ACS_WRITE_EVENT_SQL = """CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_write_event(event_type text, row_key text, detail jsonb) RETURNS void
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
"""

ACS_REJECT_HISTORY_CHANGE_SQL = """CREATE OR REPLACE FUNCTION @@SCHEMA@@.acs_reject_history_change()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'acs_reject_history_change refuses % on %', TG_OP, TG_TABLE_NAME;
END;
$$;
"""

ACS_MODE_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_mode_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_mode
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_PROJECT_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_project_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_project
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();

CREATE CONSTRAINT TRIGGER acs_project_gap_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_project
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NOT NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history('gap');
"""

ACS_SUBJECT_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_subject_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_subject
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();

CREATE CONSTRAINT TRIGGER acs_subject_gap_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_subject
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NOT NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history('gap');
"""

ACS_MEMBER_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_member_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_member
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();

CREATE CONSTRAINT TRIGGER acs_member_gap_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_member
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NOT NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history('gap');
"""

ACS_OBJECT_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_object_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_object
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_GRANT_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_grant_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_grant
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_PERMISSION_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_permission_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_permission
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_TYPE_RULE_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_type_rule_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_type_rule
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_OPERATION_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_operation_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_operation
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_ROLE_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_role_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_role
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_ROLE_PERMISSION_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_role_permission_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_role_permission
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_ASSIGNMENT_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_assignment_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_assignment
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();

CREATE CONSTRAINT TRIGGER acs_assignment_gap_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_assignment
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NULLIF(current_setting('acs.gap_rule', true), '') IS NOT NULL)
EXECUTE FUNCTION @@SCHEMA@@.acs_record_history('gap');
"""

ACS_OVERRIDE_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_override_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_override
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_SYSTEM_AUTHORITY_HISTORY_SQL = """CREATE CONSTRAINT TRIGGER acs_system_authority_history
AFTER INSERT OR UPDATE OR DELETE ON @@SCHEMA@@.acs_system_authority
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_record_history();
"""

ACS_HISTORY_STAGING_PUBLISH_SQL = """CREATE CONSTRAINT TRIGGER acs_history_staging_publish
AFTER INSERT ON @@SCHEMA@@.acs_history_staging
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION @@SCHEMA@@.acs_publish_staged_event();
"""

ACS_REJECT_HISTORY_TRIGGERS_SQL = """CREATE TRIGGER acs_history_event_reject_change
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
"""

HISTORY_TRIGGERS = {
    "acs_mode": ACS_MODE_HISTORY_SQL,
    "acs_project": ACS_PROJECT_HISTORY_SQL,
    "acs_subject": ACS_SUBJECT_HISTORY_SQL,
    "acs_member": ACS_MEMBER_HISTORY_SQL,
    "acs_object": ACS_OBJECT_HISTORY_SQL,
    "acs_grant": ACS_GRANT_HISTORY_SQL,
    "acs_permission": ACS_PERMISSION_HISTORY_SQL,
    "acs_type_rule": ACS_TYPE_RULE_HISTORY_SQL,
    "acs_operation": ACS_OPERATION_HISTORY_SQL,
    "acs_role": ACS_ROLE_HISTORY_SQL,
    "acs_role_permission": ACS_ROLE_PERMISSION_HISTORY_SQL,
    "acs_assignment": ACS_ASSIGNMENT_HISTORY_SQL,
    "acs_override": ACS_OVERRIDE_HISTORY_SQL,
    "acs_system_authority": ACS_SYSTEM_AUTHORITY_HISTORY_SQL,
}

DROP_HISTORY_TRIGGERS_SQL = """DO $$
DECLARE
    history record;
BEGIN
    FOR history IN
        SELECT t.tgname AS trigger_name, t.tgrelid::regclass AS table_name
        FROM pg_trigger t
        WHERE t.tgfoid IN (
            to_regproc('@@SCHEMA@@.acs_record_history'),
            to_regproc('@@SCHEMA@@.acs_reject_history_change')
        )
    LOOP
        EXECUTE format('DROP TRIGGER %I ON %s', history.trigger_name, history.table_name);
    END LOOP;
END;
$$;
"""

DROP_EVIDENCE_GAP_COLUMNS_SQL = """ALTER TABLE @@SCHEMA@@.acs_evidence_gap
    DROP COLUMN metric_sent_at,
    DROP COLUMN missed_count,
    DROP COLUMN writer_session_id;
"""

DROP_TABLES_SQL = """DROP TABLE @@SCHEMA@@.acs_writer_session;
DROP TABLE @@SCHEMA@@.acs_delegated_use_event;
DROP TABLE @@SCHEMA@@.acs_decision_event;
DROP TABLE @@SCHEMA@@.acs_history_digest;
DROP TABLE @@SCHEMA@@.acs_history_staging;
DROP TABLE @@SCHEMA@@.acs_history_event;
"""

DROP_FUNCTIONS_SQL = """DROP FUNCTION @@SCHEMA@@.acs_reject_history_change();
DROP FUNCTION @@SCHEMA@@.acs_publish_staged_event();
DROP FUNCTION @@SCHEMA@@.acs_write_event(text, text, jsonb);
DROP FUNCTION @@SCHEMA@@.acs_record_history();
DROP FUNCTION @@SCHEMA@@.acs_record_evidence_gap(text, text, jsonb);
DROP FUNCTION @@SCHEMA@@.acs_missing_history_setting();
DROP FUNCTION @@SCHEMA@@.acs_insert_history_event(text, text, text, jsonb, jsonb, jsonb);
DROP FUNCTION @@SCHEMA@@.acs_build_row_key(text, jsonb);
"""

DROP_PROJECT_NAME_INDEX_SQL = "DROP INDEX @@SCHEMA@@.acs_project_name_name_ix"
DROP_WRITER_COLUMN_SQL = "ALTER TABLE @@SCHEMA@@.{table} DROP COLUMN writer"
DROP_WRITER_TYPE_SQL = "DROP TYPE @@SCHEMA@@.acs_writer"


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT_SQL)
    op.execute(render(ACS_WRITER_TYPE_SQL))
    for table in HISTORY_TRIGGERS:
        op.execute(render(ACS_WRITER_COLUMN_SQL.format(table=table)))
    op.execute(render(ACS_PROJECT_NAME_INDEX_SQL))
    op.execute(render(ACS_HISTORY_EVENT_SQL))
    op.execute(render(ACS_HISTORY_STAGING_SQL))
    op.execute(render(ACS_HISTORY_DIGEST_SQL))
    op.execute(render(ACS_DECISION_EVENT_SQL))
    op.execute(render(ACS_DELEGATED_USE_EVENT_SQL))
    op.execute(render(ACS_WRITER_SESSION_SQL))
    op.execute(render(ACS_EVIDENCE_GAP_COLUMNS_SQL))
    op.execute(render(RENAME_GAP_RULE_SQL))
    op.execute(render(ACS_BUILD_ROW_KEY_SQL))
    op.execute(render(ACS_INSERT_HISTORY_EVENT_SQL))
    op.execute(render(ACS_RECORD_HISTORY_SQL))
    op.execute(render(ACS_WRITE_EVENT_SQL))
    op.execute(render(ACS_REJECT_HISTORY_CHANGE_SQL))
    for trigger_sql in HISTORY_TRIGGERS.values():
        op.execute(render(trigger_sql))
    op.execute(render(ACS_HISTORY_STAGING_PUBLISH_SQL))
    op.execute(render(ACS_REJECT_HISTORY_TRIGGERS_SQL))


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT_SQL)
    op.execute(render(DROP_HISTORY_TRIGGERS_SQL))
    op.execute(render(RESTORE_GAP_RULE_SQL))
    op.execute(render(DROP_EVIDENCE_GAP_COLUMNS_SQL))
    op.execute(render(DROP_TABLES_SQL))
    op.execute(render(DROP_FUNCTIONS_SQL))
    op.execute(render(DROP_PROJECT_NAME_INDEX_SQL))
    for table in HISTORY_TRIGGERS:
        op.execute(render(DROP_WRITER_COLUMN_SQL.format(table=table)))
    op.execute(render(DROP_WRITER_TYPE_SQL))
