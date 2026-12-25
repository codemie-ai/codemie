# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Remaps a pre-Keycloak users.id to a Keycloak-issued id, in place (EPMCDME-16560).

A user who registered before Keycloak migration keeps the id their original IDP issued;
Keycloak later issues a different `sub` for the same person. UserRemapService.remap_user
rewrites that one row's id and every table that references the old id, in a single
transaction, so the user's history/assets move with them. Username, name and email on the
existing row are NOT changed: only the id moves.
This is a request-triggered, repeatable service, not an Alembic migration: `remap_user_flow`
owns the session and its commit (matches `UserManagementService.deactivate_user_flow`'s
convention), `remap_user` itself stays session-agnostic for callers that already hold one.
"""

from __future__ import annotations

import json
from typing import Optional

from sqlalchemy import text
from sqlmodel import Session, select

from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.user_repository import user_repository
from codemie.rest_api.models.user_management import CodeMieUserDetail, UserDB
from codemie.rest_api.security.user import User
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
    UserManagementEvent,
)
from codemie.service.activity.activity_repository import activity_event_repository

_USER_NOT_FOUND = "User not found"

_SPEND_UPLOAD_LOCK_KEY = 0x4C4C4D5350454E44

_USER_ACTIVITY_ENTITY_TYPES = (ActivityEntityType.USER, ActivityEntityType.USER_BUDGET_ASSIGNMENT)

# Every single-column FOREIGN KEY whose target is users.id (in the public or codemie schema),
# discovered at run time so that a new FK added by a future migration is repointed too.
# The FK check is deferred to COMMIT (migration c6f1a2b3d4e5), so a child row still holding the
# old id would fail the transaction at commit; this pass makes sure none is left behind.
_FK_COLUMNS_REFERENCING_USERS_ID_SQL = text(
    """
    SELECT c.conrelid::regclass::text AS table_name, a.attname AS column_name
    FROM pg_constraint c
    JOIN pg_class r ON r.oid = c.confrelid
    JOIN pg_namespace n ON n.oid = r.relnamespace
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
    WHERE c.contype = 'f'
      AND r.relname = 'users'
      AND n.nspname IN ('public', 'codemie')
      AND array_length(c.conkey, 1) = 1
      AND c.confkey[1] = (
          SELECT attnum FROM pg_attribute WHERE attrelid = r.oid AND attname = 'id'
      )
    """
)

# True-FK and 1:1-PK tables: a plain `user_id` column keyed to `users.id`.
_USER_ID_FK_TABLES = (
    "user_projects",
    "user_knowledge_bases",
    "email_verification_tokens",
    "user_preferences",
    "user_profile_settings",
)

# FKs into users are DEFERRABLE INITIALLY DEFERRED by Alembic migration c6f1a2b3d4e5, so the
# PK move on `users` is checked at COMMIT, not per statement. Without that migration an
# IMMEDIATE FK would reject `UPDATE users SET id=:new` while children still point at `:old`.

# (table, column) pairs for denormalized `user_id`/`created_by` columns, with or without a DB-level FK.
_PLAIN_ID_COLUMNS = (
    ("a2a_tasks", "user_id"),
    ("agent_workspaces", "user_id"),
    ("applications", "created_by"),
    ("assistant_clone_event", "user_id"),
    ("assistant_prompt_variable_mapping", "user_id"),
    ("assistant_user_interaction", "user_id"),
    ("assistant_user_mapping", "user_id"),
    ("budgets", "created_by"),
    ("conversation_analytics", "user_id"),
    ("conversation_folders", "user_id"),
    ("conversations", "user_id"),
    ("conversation_metrics", "user_id"),
    ("cost_centers", "created_by"),
    ("kata_user_interaction", "user_id"),
    ("leaderboard_entries", "user_id"),
    ("mcp_configs", "user_id"),
    ("project_budget_groups", "created_by"),
    ("project_member_budget_assignments", "user_id"),
    ("project_spend_tracking", "user_id"),
    ("settings", "user_id"),
    ("shared_conversations", "shared_by_user_id"),
    ("skill_events", "user_id"),
    ("skill_user_interaction", "user_id"),
    ("user_data", "user_id"),
    ("user_kata_progress", "user_id"),
    ("assistants", "creator"),
    ("assistants", "marketplace_decided_by"),
    ("codeminions_sessions", "user_id"),
    ("codeminions_bulk_operations", "actor_user_id"),
    ("ai_katas", "creator_id"),
    ("repository_project_registrations", "created_by"),
    ("conversation_decisions", "decided_by"),
    ("conversation_decisions", "consumed_by"),
    ("hosted_application_storage_attempts", "quota_principal_id"),
    ("hosted_application_operations", "actor_id"),
    ("activity_events", "actor_id"),
    ("budgets", "owner_user_id"),
    ("user_budget_assignments", "user_id"),
    ("user_model_overrides", "user_id"),
    ("mm_audit_run", "triggered_by_id"),
    ("mm_llm_assessment", "requested_by_id"),
    ("mm_review_decision", "decided_by_id"),
    ("codemie.user_enrichment", "user_id"),
)

# (table, column) pairs holding a `CreatedByUser` JSONB blob (id+username+name embedded
# together). Only the `id` member changes; username and name are left as they are.
_CREATED_BY_JSONB_COLUMNS = (
    ("assistants", "created_by"),
    ("assistant_configurations", "created_by"),
    ("guardrails", "created_by"),
    ("guardrail_assignments", "created_by"),
    ("index_info", "created_by"),
    ("index_info", "updated_by"),
    ("mcp_configs", "created_by"),
    ("permissions", "created_by"),
    ("settings", "created_by"),
    ("skills", "created_by"),
    ("hosted_applications", "created_by"),
    ("share_links", "created_by"),
    ("share_links", "revoked_by"),
)

_CREATED_BY_JSONB_ARRAY_COLUMNS = (("assistants", "system_prompt_history"),)

_JSONB_USER_ID_COLUMNS = (
    ("workflows", "created_by"),
    ("workflows", "updated_by"),
    ("workflows", "yaml_config_history"),
    ("workflows", "assistants"),
    ("workflows", "tools"),
    ("workflow_executions", "created_by"),
    ("workflow_executions", "updated_by"),
    ("conversations", "final_operator_mark"),
    ("background_tasks", '"user"'),
    ("assistants", "toolkits"),
    ("assistants", "nested_assistants"),
    ("assistants", "agent_card"),
    ("assistant_configurations", "toolkits"),
    ("assistant_configurations", "mcp_servers"),
    ("assistant_configurations", "agent_card"),
    ("skills", "toolkits"),
    ("assistant_mcp_servers", "options"),
    ("skill_mcp_servers", "options"),
)

REMAPPED_ID_COLUMNS: tuple[tuple[str, str], ...] = (
    *((table, "user_id") for table in _USER_ID_FK_TABLES),
    *_PLAIN_ID_COLUMNS,
    *_CREATED_BY_JSONB_COLUMNS,
    *_CREATED_BY_JSONB_ARRAY_COLUMNS,
    *_JSONB_USER_ID_COLUMNS,
    ("permissions", "principal_id"),
    ("hosted_application_user_state", "principal_id"),
    ("hosted_application_view_sessions", "principal_id"),
    ("codeminions_compute_usage", "user_id"),
    ("codeminions_quota_notices", "user_id"),
    ("hosted_application_user_interactions", "user_id"),
    ("litellm_spend_logs", "attr_user_id"),
    ("activity_events", "entity_id"),
)

_ACTOR_RECORD = "Records who performed an action; history keeps the id used at that time."
_PRINCIPAL_NAME = "Holds a principal name, not a user id."

EXCLUDED_ID_COLUMNS: dict[tuple[str, str], str] = {
    ("project_budget_assignments", "assigned_by"): _ACTOR_RECORD,
    ("project_member_budget_assignments", "assigned_by"): _ACTOR_RECORD,
    ("user_budget_assignments", "assigned_by"): _ACTOR_RECORD,
    ("dynamic_config", "updated_by"): _ACTOR_RECORD,
    ("codeminions_projects", "updated_by"): _ACTOR_RECORD,
    ("hosted_application_covers", "updated_by"): _ACTOR_RECORD,
    ("toolkit_governance_policy", "updated_by"): _ACTOR_RECORD,
    ("admin_global_default", "updated_by_id"): _ACTOR_RECORD,
    ("llm_model_status", "updated_by_id"): _ACTOR_RECORD,
    ("integration_gateway_audit", "user_id"): _ACTOR_RECORD,
    ("activity_events", "attributes"): _ACTOR_RECORD,
    ("hosted_application_operations", "audit_details"): _ACTOR_RECORD,
    ("hosted_application_operations", "replay_body"): _ACTOR_RECORD,
    ("agent_workspace_files", "blob_owner"): "Keys the location of the stored blob, which the remap does not move.",
    ("agent_workspace_files", "origin_blob_owner"): (
        "Keys the location of the stored blob, which the remap does not move."
    ),
    ("codeminions_owner_leases", "owner_id"): "Identifies a process, not a user.",
    ("conversations", "active_turn_owner"): "A turn counter, not a user id.",
    ("litellm_spend_logs", "end_user"): _PRINCIPAL_NAME,
    ("litellm_spend_logs", "attr_principal"): _PRINCIPAL_NAME,
    ("litellm_spend_hourly", "end_user"): _PRINCIPAL_NAME,
    ("litellm_spend_hourly", "attr_principal"): _PRINCIPAL_NAME,
    ("litellm_spend_hourly", "attr_user_id"): "Maintained by the triggers on `litellm_spend_logs`.",
    ("idp_user_snapshots", "id"): "Nothing reads or writes this table.",
}


class UserRemapService:
    """Rewrites every DB reference from an old users.id to a new one, in one transaction."""

    @staticmethod
    def remap_user_flow(old_user_id: str, new_user_id: str, actor: User) -> Optional[CodeMieUserDetail]:
        """Remap `old_user_id` to `new_user_id` and return the remapped user's detail view.

        Owns the session and its commit end to end (matches
        `UserManagementService.deactivate_user_flow`'s convention); the router only validates
        the feature flag and delegates here.
        """
        from codemie.clients.postgres import get_session
        from codemie.service.user.user_management_service import user_management_service

        with get_session() as session:
            remapped = UserRemapService.remap_user(session, old_user_id, new_user_id, actor)
            session.commit()
            return user_management_service.get_user_with_relationships(session, remapped.id, actor.id, True, False)

    @staticmethod
    def remap_user(
        session: Session,
        old_user_id: str,
        new_user_id: str,
        actor: User,
    ) -> UserDB:
        """Remap `old_user_id` to `new_user_id`, transferring the id and every reference to it.

        Only the id changes. Username, name and email on the row are left untouched.
        This is a PK change on the existing row, never a merge of two rows: `old_user_id`
        must already exist.

        Args:
            session: Caller-owned session; the caller commits (see `remap_user_flow`).
            old_user_id: The pre-Keycloak id currently on the row.
            new_user_id: The Keycloak-issued id to move the row to.
            actor: The superadmin performing the remap (for the audit log).

        Returns:
            The UserDB row at its new id.

        Raises:
            ExtendedHTTPException: 404 if `old_user_id` has no row; 409 if `new_user_id` is
                already the id of a different row.
        """
        if not UserRemapService._lock_old_user_row(session, old_user_id):
            already_remapped = session.get(UserDB, new_user_id)
            if already_remapped is not None:
                return already_remapped
            raise ExtendedHTTPException(code=404, message=_USER_NOT_FOUND)
        if old_user_id == new_user_id:
            return session.get(UserDB, new_user_id)
        UserRemapService._preflight_check_conflicts(session, old_user_id, new_user_id)

        UserRemapService._remap_core_row_and_true_fk_tables(session, old_user_id, new_user_id)
        UserRemapService._update_plain_id_columns(session, old_user_id, new_user_id)
        UserRemapService._update_fk_columns_referencing_users_id(session, old_user_id, new_user_id)
        UserRemapService._update_created_by_jsonb(session, old_user_id, new_user_id)
        UserRemapService._remap_user_grants(session, old_user_id, new_user_id)
        UserRemapService._remap_hosted_user_state(session, old_user_id, new_user_id)
        UserRemapService._remap_codeminions_quota(session, old_user_id, new_user_id)
        UserRemapService._remap_hosted_interactions(session, old_user_id, new_user_id)
        UserRemapService._remap_spend_ledger(session, old_user_id, new_user_id)
        UserRemapService._remap_activity_subjects(session, old_user_id, new_user_id)

        remapped = user_repository.get_by_id(session, new_user_id)
        if not remapped:
            raise ExtendedHTTPException(code=404, message=_USER_NOT_FOUND)

        activity_event_repository.insert(
            ActivityEventCreate(
                domain=ActivityDomain.USER_MANAGEMENT,
                event_type=UserManagementEvent.USER_REMAPPED,
                entity_type=ActivityEntityType.USER,
                entity_id=new_user_id,
                entity_label=remapped.name or remapped.email,
                project_name=None,
                actor_id=actor.id,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
                attributes={"old_id": old_user_id, "new_id": new_user_id, "actor_user_id": actor.id},
            ),
            session,
        )
        return remapped

    @staticmethod
    def _lock_old_user_row(session: Session, old_user_id: str) -> bool:
        """Lock the old `users` row (SELECT ... FOR UPDATE) for the rest of the transaction.

        Serialises concurrent remaps of the same user: a second caller blocks here until the
        first commits or rolls back, then sees the row gone and takes the already-remapped path.
        Returns False when no row has `old_user_id`.
        """
        return session.exec(select(UserDB).where(UserDB.id == old_user_id).with_for_update()).first() is not None

    @staticmethod
    def _preflight_check_conflicts(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Raise 409 if `new_user_id` already belongs to a *different* users row.

        Checked before any mutation, so a rejected request changes nothing and a PK collision
        never reaches the database as an unhandled IntegrityError (500).
        """
        existing = user_repository.get_by_id(session, new_user_id)
        if existing and existing.id != old_user_id:
            raise ExtendedHTTPException(code=409, message="User ID already exists")

    @staticmethod
    def _remap_core_row_and_true_fk_tables(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Move the `users` PK and cascade it through true-FK / 1:1-PK tables."""
        # No schema change here: the deferrable FKs come from the migration (see module note above).
        session.execute(text("SET CONSTRAINTS ALL DEFERRED"))

        session.execute(
            text("UPDATE users SET id = :new_id WHERE id = :old_id"),
            {"new_id": new_user_id, "old_id": old_user_id},
        )

        for table in _USER_ID_FK_TABLES:
            session.execute(
                text(f"UPDATE {table} SET user_id = :new_id WHERE user_id = :old_id"),  # noqa: S608
                {"new_id": new_user_id, "old_id": old_user_id},
            )

    @staticmethod
    def _update_plain_id_columns(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Reassign denormalized `user_id`/`created_by`(str) columns with no DB-level FK."""
        for table, column in _PLAIN_ID_COLUMNS:
            session.execute(
                text(f"UPDATE {table} SET {column} = :new_id WHERE {column} = :old_id"),  # noqa: S608
                {"new_id": new_user_id, "old_id": old_user_id},
            )

    @staticmethod
    def _update_fk_columns_referencing_users_id(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Repoint every FK column that references users.id (discovered from pg_constraint)."""
        for row in session.execute(_FK_COLUMNS_REFERENCING_USERS_ID_SQL).fetchall():
            column = '"' + row.column_name.replace('"', '""') + '"'
            session.execute(
                text(f"UPDATE {row.table_name} SET {column} = :new_id WHERE {column} = :old_id"),  # noqa: S608
                {"new_id": new_user_id, "old_id": old_user_id},
            )

    @staticmethod
    def _update_created_by_jsonb(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Rewrite the `id` member of `CreatedByUser` JSONB blobs in place."""
        params = {"old_id": old_user_id, "new_id": new_user_id}
        for table, column in _CREATED_BY_JSONB_COLUMNS:
            session.execute(
                text(
                    f"UPDATE {table} "  # noqa: S608
                    f"SET {column} = jsonb_set({column}, '{{id}}', to_jsonb(CAST(:new_id AS text))) "
                    f"WHERE {column}->>'id' = :old_id"
                ),
                params,
            )

        pairs = {
            "old_pair": '"user_id": ' + json.dumps(old_user_id, ensure_ascii=False),
            "new_pair": '"user_id": ' + json.dumps(new_user_id, ensure_ascii=False),
        }
        for table, column in _JSONB_USER_ID_COLUMNS:
            session.execute(
                text(
                    f"UPDATE {table} "  # noqa: S608
                    f"SET {column} = CAST(replace(CAST({column} AS text), :old_pair, :new_pair) AS jsonb) "
                    f"WHERE strpos(CAST({column} AS text), :old_pair) > 0"
                ),
                pairs,
            )

        # JSONB arrays of {created_by, ...} entries; only the entries whose embedded created_by.id
        # matches are rewritten, element by element.
        for table, column in _CREATED_BY_JSONB_ARRAY_COLUMNS:
            session.execute(
                text(
                    f"""
                    UPDATE {table}
                    SET {column} = (
                        SELECT jsonb_agg(
                            CASE
                                WHEN elem->'created_by'->>'id' = :old_id
                                    THEN jsonb_set(elem, '{{created_by,id}}', to_jsonb(CAST(:new_id AS text)))
                                ELSE elem
                            END
                        )
                        FROM jsonb_array_elements({column}) AS elem
                    )
                    WHERE {column} IS NOT NULL
                      AND EXISTS (
                          SELECT 1 FROM jsonb_array_elements({column}) e
                          WHERE e->'created_by'->>'id' = :old_id
                      )
                    """  # noqa: S608
                ),
                params,
            )

    @staticmethod
    def _remap_user_grants(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Move named grants; where both ids hold one on a resource, keep one row with the higher level."""
        params = {"old_id": old_user_id, "new_id": new_user_id}
        same_grant = (
            "o.principal_type = 'USER' AND n.principal_type = 'USER' "
            "AND o.principal_id = :old_id AND n.principal_id = :new_id "
            "AND o.resource_type = n.resource_type AND o.resource_id = n.resource_id"
        )
        session.execute(
            text(
                "UPDATE permissions AS o "  # noqa: S608
                "SET permission_level = GREATEST(o.permission_level, n.permission_level), "
                "can_download = o.can_download OR n.can_download, "
                "grant_source = CASE WHEN o.grant_source = 'link' THEN n.grant_source ELSE o.grant_source END, "
                "source_link_id = CASE WHEN o.grant_source = 'link' THEN n.source_link_id ELSE o.source_link_id END "
                f"FROM permissions AS n WHERE {same_grant}"
            ),
            params,
        )
        session.execute(text(f"DELETE FROM permissions AS n USING permissions AS o WHERE {same_grant}"), params)  # noqa: S608
        session.execute(
            text(
                "UPDATE permissions AS o SET principal_id = :new_id "
                "WHERE o.principal_type = 'USER' AND o.principal_id = :old_id"
            ),
            params,
        )

    @staticmethod
    def _remap_hosted_user_state(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Re-key the storage state and view sessions, in the order their non-deferrable FKs allow."""
        params = {"old_id": old_user_id, "new_id": new_user_id}
        session.execute(
            text(
                "INSERT INTO hosted_application_user_state "
                "(principal_id, byte_limit, stored_bytes, reserved_bytes, auth_revoked_before, revision, updated_at) "
                "SELECT :new_id, byte_limit, stored_bytes, reserved_bytes, auth_revoked_before, revision, updated_at "
                "FROM hosted_application_user_state WHERE principal_id = :old_id FOR UPDATE "
                "ON CONFLICT (principal_id) DO UPDATE SET "
                "byte_limit = EXCLUDED.byte_limit, "
                "stored_bytes = hosted_application_user_state.stored_bytes + EXCLUDED.stored_bytes, "
                "reserved_bytes = hosted_application_user_state.reserved_bytes + EXCLUDED.reserved_bytes, "
                "auth_revoked_before = GREATEST("
                "hosted_application_user_state.auth_revoked_before, EXCLUDED.auth_revoked_before), "
                "revision = GREATEST(hosted_application_user_state.revision, EXCLUDED.revision) + 1, "
                "updated_at = CURRENT_TIMESTAMP"
            ),
            params,
        )
        session.execute(
            text("UPDATE hosted_application_view_sessions SET principal_id = :new_id WHERE principal_id = :old_id"),
            params,
        )
        session.execute(text("DELETE FROM hosted_application_user_state WHERE principal_id = :old_id"), params)

    @staticmethod
    def _remap_codeminions_quota(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Move compute usage and quota notices, adding up seconds used under both ids."""
        params = {"old_id": old_user_id, "new_id": new_user_id}
        session.execute(
            text(
                "INSERT INTO codeminions_compute_usage (project, user_id, month_start, size, seconds) "
                "SELECT project, :new_id, month_start, size, seconds "
                "FROM codeminions_compute_usage WHERE user_id = :old_id FOR UPDATE "
                "ON CONFLICT (project, user_id, month_start, size) DO UPDATE SET "
                "seconds = codeminions_compute_usage.seconds + EXCLUDED.seconds"
            ),
            params,
        )
        session.execute(text("DELETE FROM codeminions_compute_usage WHERE user_id = :old_id"), params)
        session.execute(
            text(
                "DELETE FROM codeminions_quota_notices AS n USING codeminions_quota_notices AS o "
                "WHERE n.user_id = :new_id AND o.user_id = :old_id "
                "AND n.scope_kind = o.scope_kind AND n.scope_key = o.scope_key AND n.month = o.month"
            ),
            params,
        )
        session.execute(text("UPDATE codeminions_quota_notices SET user_id = :new_id WHERE user_id = :old_id"), params)

    @staticmethod
    def _remap_hosted_interactions(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Move last-opened records; the old id's record wins over one of the new id for the same app."""
        params = {"old_id": old_user_id, "new_id": new_user_id}
        session.execute(
            text(
                "DELETE FROM hosted_application_user_interactions AS n "
                "USING hosted_application_user_interactions AS o "
                "WHERE n.user_id = :new_id AND o.user_id = :old_id AND n.app_id = o.app_id"
            ),
            params,
        )
        session.execute(
            text("UPDATE hosted_application_user_interactions SET user_id = :new_id WHERE user_id = :old_id"), params
        )

    @staticmethod
    def _remap_spend_ledger(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Move per-person spend once no spend upload is running."""
        session.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": _SPEND_UPLOAD_LOCK_KEY})
        session.execute(
            text("UPDATE litellm_spend_logs SET attr_user_id = :new_id WHERE attr_user_id = :old_id"),
            {"old_id": old_user_id, "new_id": new_user_id},
        )

    @staticmethod
    def _remap_activity_subjects(session: Session, old_user_id: str, new_user_id: str) -> None:
        """Move `entity_id` on activity records whose entity type identifies a user."""
        session.execute(
            text(
                "UPDATE activity_events SET entity_id = :new_id "
                "WHERE entity_type = ANY(:entity_types) AND entity_id = :old_id"
            ),
            {"old_id": old_user_id, "new_id": new_user_id, "entity_types": list(_USER_ACTIVITY_ENTITY_TYPES)},
        )


# Singleton instance (matches UserManagementService's convention)
user_remap_service = UserRemapService()
