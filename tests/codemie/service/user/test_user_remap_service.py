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

"""UserRemapService tests (EPMCDME-16560)."""

import importlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel
from sqlmodel import SQLModel

import codemie
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.base import PydanticListType, PydanticType
from codemie.service.user.user_remap_service import EXCLUDED_ID_COLUMNS, REMAPPED_ID_COLUMNS, UserRemapService
from codemie_acs.models import ACS_METADATA

_MOD = "codemie.service.user.user_remap_service"


def _remap_event(remapped):
    actor = SimpleNamespace(id="root-1", email="root@example.com", name="Root")
    with (
        patch.object(UserRemapService, "_lock_old_user_row", return_value=True),
        patch.object(UserRemapService, "_preflight_check_conflicts"),
        patch.object(UserRemapService, "_remap_core_row_and_true_fk_tables"),
        patch.object(UserRemapService, "_update_plain_id_columns"),
        patch.object(UserRemapService, "_update_fk_columns_referencing_users_id"),
        patch.object(UserRemapService, "_update_created_by_jsonb"),
        patch(f"{_MOD}.user_repository") as repo,
        patch(f"{_MOD}.activity_event_repository") as activity,
    ):
        repo.get_by_id.return_value = remapped
        UserRemapService.remap_user(MagicMock(), "old-id", "new-id", actor)
    return activity.insert.call_args.args[0]


def test_user_remapped_event_carries_the_target_users_name_as_label():
    event = _remap_event(SimpleNamespace(id="new-id", name="Alice", email="alice@example.com"))

    assert (event.entity_type, event.entity_id, event.entity_label) == ("user", "new-id", "Alice")


def test_user_remapped_event_label_falls_back_to_email_without_a_name():
    event = _remap_event(SimpleNamespace(id="new-id", name=None, email="alice@example.com"))

    assert event.entity_label == "alice@example.com"


def _run_remap(old_id="old-id", new_id="new-id", lock=True):
    actor = SimpleNamespace(id="root-1", email="root@example.com", name="Root")
    session = MagicMock()
    session.get.return_value = SimpleNamespace(id=new_id)
    with (
        patch.object(UserRemapService, "_lock_old_user_row", return_value=lock),
        patch.object(UserRemapService, "_preflight_check_conflicts"),
        patch(f"{_MOD}.user_repository") as repo,
        patch(f"{_MOD}.activity_event_repository"),
    ):
        repo.get_by_id.return_value = SimpleNamespace(id=new_id, name="Alice", email="alice@example.com")
        UserRemapService.remap_user(session, old_id, new_id, actor)
    return session


def _executed(old_id="old-id", new_id="new-id"):
    return [
        (" ".join(str(call.args[0]).split()), call.args[1] if len(call.args) > 1 else None)
        for call in _run_remap(old_id, new_id).execute.call_args_list
    ]


def _updates(executed, table, column):
    return [(sql, params) for sql, params in executed if sql.startswith(f"UPDATE {table} SET {column} =")]


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("assistants", "creator"),
        ("budgets", "created_by"),
        ("codemie.user_enrichment", "user_id"),
    ],
)
def test_plain_id_column_is_moved_to_the_new_id_only_in_the_old_ids_rows(table: str, column: str) -> None:
    statements = _updates(_executed(), table, column)

    assert statements == [
        (
            f"UPDATE {table} SET {column} = :new_id WHERE {column} = :old_id",
            {"old_id": "old-id", "new_id": "new-id"},
        )
    ]


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("assistants", "created_by"),
        ("share_links", "created_by"),
        ("share_links", "revoked_by"),
        ("hosted_applications", "created_by"),
    ],
)
def test_created_by_id_is_moved_to_the_new_id_only_in_the_old_ids_rows(table: str, column: str) -> None:
    ((sql, params),) = _updates(_executed(), table, column)

    assert sql.endswith(f"WHERE {column}->>'id' = :old_id")
    assert params == {"old_id": "old-id", "new_id": "new-id"}


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("workflows", "updated_by"),
        ("workflow_executions", "created_by"),
        ("assistants", "toolkits"),
        ("background_tasks", '"user"'),
    ],
)
def test_user_id_inside_json_is_replaced_as_a_json_escaped_pair(table: str, column: str) -> None:
    old_id = 'a"é'

    ((sql, params),) = _updates(_executed(old_id=old_id), table, column)

    assert sql == (
        f"UPDATE {table} SET {column} = CAST(replace(CAST({column} AS text), :old_pair, :new_pair) AS jsonb) "
        f"WHERE strpos(CAST({column} AS text), :old_pair) > 0"
    )
    assert params["old_pair"] == '"user_id": "a\\"é"'
    assert json.loads("{" + params["new_pair"] + "}") == {"user_id": "new-id"}


def test_activity_event_entity_id_is_moved_only_on_records_about_a_user() -> None:
    statements = _updates(_executed(), "activity_events", "entity_id")

    assert statements == [
        (
            "UPDATE activity_events SET entity_id = :new_id "
            "WHERE entity_type = ANY(:entity_types) AND entity_id = :old_id",
            {"old_id": "old-id", "new_id": "new-id", "entity_types": ["user", "user_budget_assignment"]},
        )
    ]


def test_user_shares_are_merged_then_deduplicated_then_moved() -> None:
    statements = [(sql, params) for sql, params in _executed() if "principal_id" in sql and " permissions AS " in sql]

    (merge, _), (delete, _), (rekey, _) = statements
    assert merge.startswith("UPDATE permissions AS o SET permission_level = GREATEST(")
    assert "can_download = o.can_download OR n.can_download" in merge
    assert "grant_source = CASE WHEN o.grant_source = 'link' THEN n.grant_source ELSE o.grant_source END" in merge
    assert "source_link_id = CASE WHEN o.grant_source = 'link' THEN n.source_link_id" in merge
    assert delete.startswith("DELETE FROM permissions AS n USING permissions AS o")
    assert rekey == (
        "UPDATE permissions AS o SET principal_id = :new_id "
        "WHERE o.principal_type = 'USER' AND o.principal_id = :old_id"
    )
    for sql in (merge, delete):
        assert "o.principal_type = 'USER'" in sql
        assert "n.principal_type = 'USER'" in sql
        assert "o.principal_id = :old_id AND n.principal_id = :new_id" in sql
        assert "o.resource_type = n.resource_type AND o.resource_id = n.resource_id" in sql
    assert all(params == {"old_id": "old-id", "new_id": "new-id"} for _, params in statements)


def test_remap_to_the_same_id_runs_no_statement() -> None:
    session = _run_remap("same-id", "same-id")

    session.execute.assert_not_called()


def _on_table(table):
    return [sql for sql, _ in _executed() if re.match(rf"(INSERT INTO|UPDATE|DELETE FROM) {table}\b", sql)]


def test_hosted_state_is_copied_then_sessions_repointed_then_old_state_deleted() -> None:
    statements = [
        sql for sql, _ in _executed() if "hosted_application_user_state" in sql or "hosted_application_view_" in sql
    ]

    upsert, sessions, delete = statements
    assert upsert.startswith(
        "INSERT INTO hosted_application_user_state "
        "(principal_id, byte_limit, stored_bytes, reserved_bytes, auth_revoked_before, revision, updated_at) "
        "SELECT :new_id, byte_limit, stored_bytes, reserved_bytes, auth_revoked_before, revision, updated_at "
        "FROM hosted_application_user_state WHERE principal_id = :old_id FOR UPDATE "
        "ON CONFLICT (principal_id) DO UPDATE SET "
    )
    assert "stored_bytes = hosted_application_user_state.stored_bytes + EXCLUDED.stored_bytes" in upsert
    assert "reserved_bytes = hosted_application_user_state.reserved_bytes + EXCLUDED.reserved_bytes" in upsert
    assert "byte_limit = EXCLUDED.byte_limit" in upsert
    assert "auth_revoked_before = GREATEST(" in upsert
    assert "revision = GREATEST(hosted_application_user_state.revision, EXCLUDED.revision) + 1" in upsert
    assert sessions == (
        "UPDATE hosted_application_view_sessions SET principal_id = :new_id WHERE principal_id = :old_id"
    )
    assert delete == "DELETE FROM hosted_application_user_state WHERE principal_id = :old_id"


def test_compute_seconds_are_added_before_the_old_rows_are_deleted() -> None:
    upsert, delete = _on_table("codeminions_compute_usage")

    assert upsert.startswith(
        "INSERT INTO codeminions_compute_usage (project, user_id, month_start, size, seconds) "
        "SELECT project, :new_id, month_start, size, seconds "
        "FROM codeminions_compute_usage WHERE user_id = :old_id FOR UPDATE "
        "ON CONFLICT (project, user_id, month_start, size) DO UPDATE SET "
    )
    assert "seconds = codeminions_compute_usage.seconds + EXCLUDED.seconds" in upsert
    assert delete == "DELETE FROM codeminions_compute_usage WHERE user_id = :old_id"


@pytest.mark.parametrize(
    ("table", "keys"),
    [
        ("codeminions_quota_notices", ("scope_kind", "scope_key", "month")),
        ("hosted_application_user_interactions", ("app_id",)),
    ],
)
def test_clashing_rows_of_the_new_id_are_deleted_before_the_move(table: str, keys: tuple[str, ...]) -> None:
    delete, update = _on_table(table)

    assert delete.startswith(f"DELETE FROM {table} AS n USING {table} AS o")
    assert "n.user_id = :new_id AND o.user_id = :old_id" in delete
    for key in keys:
        assert f"n.{key} = o.{key}" in delete
    assert update == f"UPDATE {table} SET user_id = :new_id WHERE user_id = :old_id"


def test_spend_ledger_is_moved_under_the_uploader_lock() -> None:
    executed = _executed()
    lock = next(i for i, (sql, _) in enumerate(executed) if "pg_advisory_xact_lock" in sql)
    update = next(i for i, (sql, _) in enumerate(executed) if sql.startswith("UPDATE litellm_spend_logs "))

    assert lock < update
    assert executed[lock][1] == {"lock_key": 5497854265336876612}
    assert executed[update] == (
        "UPDATE litellm_spend_logs SET attr_user_id = :new_id WHERE attr_user_id = :old_id",
        {"old_id": "old-id", "new_id": "new-id"},
    )


_ID_COLUMN_NAME = re.compile(
    r"(^|_)(user_id|principal_id|actor_id|creator_id|owner_id|subject_id|grantor_id"
    r"|by|by_id|by_user_id|creator|principal|owner|user)$"
)
_MODEL_LESS_COLUMNS = {
    ("project_spend_tracking", "user_id"),
    ("toolkit_governance_policy", "updated_by"),
    ("idp_user_snapshots", "id"),
}
_ACCESS_CONTROL_COLUMNS = (
    ("acs_subject", "id"),
    ("acs_member", "subject_id"),
    ("acs_object", "owner_id"),
    ("acs_grant", "principal_id"),
    ("acs_assignment", "subject_id"),
    ("acs_assignment", "grantor_id"),
    ("acs_override", "subject_id"),
    ("acs_override", "grantor_id"),
    ("acs_sync_error", "subject_id"),
    ("acs_evidence_gap", "subject_id"),
)
_ACCESS_CONTROL_HISTORY_COLUMNS = (
    ("acs_history_event", "actor_id"),
    ("acs_history_event", "subject_id"),
    ("acs_decision_event", "subject_id"),
    ("acs_delegated_use_event", "actor_id"),
    ("acs_delegated_use_event", "credential_owner_id"),
    ("acs_delegated_use_event", "subject_id"),
)
_ALL_EXCLUDED_ID_COLUMNS = {
    **EXCLUDED_ID_COLUMNS,
    **dict.fromkeys(_ACCESS_CONTROL_COLUMNS, "The access control system moves rights to the new id itself."),
    **dict.fromkeys(_ACCESS_CONTROL_HISTORY_COLUMNS, "Access control history is append-only and rejects updates."),
}


def _bare(columns):
    return [(table.split(".")[-1], column.strip('"')) for table, column in columns]


def _holds_user_id(annotation, seen):
    if annotation is CreatedByUser:
        return True
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation in seen:
            return False
        seen.add(annotation)
        if {"user_id", "principal_id"} & annotation.model_fields.keys():
            return True
        return any(_holds_user_id(field.annotation, seen) for field in annotation.model_fields.values())
    return any(_holds_user_id(argument, seen) for argument in get_args(annotation))


def _model_tables():
    root = Path(codemie.__file__).parent
    for path in root.rglob("*.py"):
        if "table=True" in path.read_text(encoding="utf-8"):
            importlib.import_module(".".join(("codemie", *path.relative_to(root).with_suffix("").parts)))
    foreign = {
        mapper.local_table
        for mapper in SQLModel._sa_registry.mappers
        if not mapper.class_.__module__.startswith("codemie.")
    }
    return [table for table in SQLModel.metadata.tables.values() if table not in foreign] + list(
        ACS_METADATA.tables.values()
    )


def _columns_holding_a_user_id(tables):
    return {
        (table.name, column.name)
        for table in tables
        for column in table.columns
        if _ID_COLUMN_NAME.search(column.name)
        or (
            isinstance(column.type, PydanticType | PydanticListType)
            and _holds_user_id(column.type.pydantic_type, set())
        )
    }


def test_every_user_id_column_is_either_remapped_or_excluded_with_a_reason() -> None:
    detected = _columns_holding_a_user_id(_model_tables())
    remapped = set(_bare(REMAPPED_ID_COLUMNS))
    excluded = set(_bare(_ALL_EXCLUDED_ID_COLUMNS))

    assert sorted(detected - remapped - excluded) == []
    assert sorted(remapped & excluded) == []
    assert all(reason.strip() for reason in _ALL_EXCLUDED_ID_COLUMNS.values())


def test_every_listed_column_exists() -> None:
    existing = {(table.name, column.name) for table in _model_tables() for column in table.columns}
    listed = set(_bare(REMAPPED_ID_COLUMNS)) | set(_bare(_ALL_EXCLUDED_ID_COLUMNS))

    assert sorted(listed - existing - _MODEL_LESS_COLUMNS) == []


def _written_columns(sql: str) -> set[str]:
    inserted = re.match(r"INSERT INTO \S+ \(([^)]*)\)", sql)
    if inserted:
        return set(inserted[1].split(", "))
    return set(re.findall(r'(?:\bSET|,) ("?\w+"?) = ', sql))


def test_every_remapped_column_is_written_by_a_statement() -> None:
    executed = [sql for sql, _ in _executed()]

    unwritten = [
        (table, column)
        for table, column in REMAPPED_ID_COLUMNS
        if not any(
            re.match(rf"(UPDATE|INSERT INTO) {re.escape(table)}\b", sql) and column in _written_columns(sql)
            for sql in executed
        )
    ]

    assert REMAPPED_ID_COLUMNS
    assert unwritten == []


@pytest.mark.parametrize("old_row_exists", [True, False])
def test_remap_leaves_the_commit_to_the_caller(old_row_exists: bool) -> None:
    session = _run_remap(lock=old_row_exists)

    session.commit.assert_not_called()
    assert session.execute.called is old_row_exists
