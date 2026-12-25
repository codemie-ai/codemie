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

"""SQLite tests for CodeMinionsBulkRepository and the bulk/indexes Alembic migration."""

from __future__ import annotations

import importlib.util
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_bulk_repository import CodeMinionsBulkRepository
from codemie.rest_api.models.codeminions import (
    BULK_OPERATION_ITEMS_TABLE,
    BULK_OPERATIONS_TABLE,
    BulkItemOutcome,
    BulkOperationStatus,
    CodeMinionsBulkOperation,
    CodeMinionsBulkOperationItem,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [CodeMinionsBulkOperation.__table__, CodeMinionsBulkOperationItem.__table__]
MIGRATIONS_DIR = Path(__file__).resolve().parents[3] / "src" / "external" / "alembic" / "versions"
MIGRATION_PATH = MIGRATIONS_DIR / "b8e4f2a1c9d0_codeminions_admin_bulk_and_indexes.py"


@pytest.fixture
def engine():
    eng = constrained_sqlite_engine()
    SQLModel.metadata.create_all(eng, tables=TABLES)
    yield eng
    eng.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsBulkRepository(engine=engine)


def _sample_items(count: int) -> list[dict]:
    return [
        {
            "session_id": f"sess-{i:04d}",
            "eligible": i % 2 == 0,
            "outcome": BulkItemOutcome.SKIPPED if i % 2 != 0 else None,
            "reason": "already_stopped" if i % 2 != 0 else None,
            "status_snapshot": "work" if i % 2 == 0 else "stopped",
            "revoked_snapshot": False,
        }
        for i in range(count)
    ]


def test_create_and_get_operation_with_items(repo):
    now = datetime(2026, 12, 23, 12, 0, 0)
    expires = now + timedelta(minutes=15)

    op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=2,
        ineligible_count=1,
        items=_sample_items(3),
        reason="maintenance",
        expires_at=expires,
        now=now,
    )

    fetched = repo.get_operation(op.id)
    assert fetched is not None
    assert fetched.actor_user_id == "admin-1"
    assert fetched.action == "stop"
    assert fetched.scope == "selected"
    assert fetched.status == BulkOperationStatus.PREVIEWED
    assert fetched.eligible_count == 2
    assert fetched.ineligible_count == 1
    assert fetched.reason == "maintenance"
    assert fetched.created_at == now
    assert fetched.executed_at is None
    assert fetched.expires_at == expires

    items, total = repo.list_items(op.id, page=0, per_page=10)
    assert total == 3
    # Unfinished-first ordering: pending/NULL (sess-0000, sess-0002) before skipped (sess-0001)
    assert [item.session_id for item in items] == ["sess-0000", "sess-0002", "sess-0001"]
    assert items[0].eligible is True
    assert items[0].outcome is None
    assert items[2].eligible is False
    assert items[2].outcome == BulkItemOutcome.SKIPPED


def test_create_operation_chunks_large_item_lists(repo):
    op = repo.create_operation(
        actor_user_id="admin-1",
        action="revoke",
        scope="all",
        eligible_count=550,
        ineligible_count=0,
        items=[{"session_id": f"sess-{i:04d}", "eligible": True} for i in range(550)],
    )
    items, total = repo.list_items(op.id, page=0, per_page=100)
    assert total == 550
    assert len(items) == 100


def test_unique_constraint_on_operation_and_session(engine, repo):
    op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=1,
        ineligible_count=0,
        items=[{"session_id": "sess-dup", "eligible": True}],
    )
    with pytest.raises(IntegrityError):
        with Session(engine) as db:
            db.add(CodeMinionsBulkOperationItem(operation_id=op.id, session_id="sess-dup", eligible=True))
            db.commit()


def test_claim_execution_is_single_winner_and_enforces_actor_and_expiry(repo):
    now = datetime(2026, 12, 23, 12, 0, 0)
    op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=1,
        ineligible_count=0,
        items=[{"session_id": "sess-1", "eligible": True}],
        expires_at=now + timedelta(minutes=10),
        now=now,
    )

    # Wrong actor cannot claim
    assert repo.claim_execution(op.id, "other-admin", now=now + timedelta(seconds=5)) is False
    # Expired cannot claim
    assert repo.claim_execution(op.id, "admin-1", now=now + timedelta(minutes=10)) is False

    # Concurrent claim: exactly one winner
    exec_time = now + timedelta(seconds=30)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda i: repo.claim_execution(op.id, "admin-1", reason=f"reason-{i}", now=exec_time),
                range(4),
            )
        )
    assert results.count(True) == 1
    assert results.count(False) == 3

    claimed = repo.get_operation(op.id)
    assert claimed is not None
    assert claimed.status == BulkOperationStatus.EXECUTING
    assert claimed.executed_at == exec_time
    assert claimed.reason is not None and claimed.reason.startswith("reason-")

    # Finish execution
    assert repo.finish_execution(op.id, now=exec_time + timedelta(seconds=10)) is True
    assert repo.finish_execution(op.id, now=exec_time + timedelta(seconds=20)) is False
    finished = repo.get_operation(op.id)
    assert finished is not None
    assert finished.status == BulkOperationStatus.EXECUTED


def test_update_item_and_update_items_and_counts(repo):
    now = datetime(2026, 12, 23, 12, 0, 0)
    op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="filtered",
        eligible_count=4,
        ineligible_count=1,
        items=[
            {"session_id": "s1", "eligible": True},
            {"session_id": "s2", "eligible": True},
            {"session_id": "s3", "eligible": True},
            {"session_id": "s4", "eligible": True},
            {"session_id": "s5", "eligible": False, "outcome": BulkItemOutcome.SKIPPED, "reason": "already_stopped"},
        ],
        now=now,
    )

    assert (
        repo.update_item(
            op.id,
            "s1",
            outcome=BulkItemOutcome.COMPLETED,
            shutdown_confirmed=True,
            retryable=False,
            status_snapshot="stopped",
            now=now + timedelta(seconds=1),
        )
        is True
    )
    assert repo.update_item(op.id, "missing", outcome=BulkItemOutcome.FAILED) is False

    updated = repo.update_items(
        op.id,
        [
            {"session_id": "s2", "outcome": BulkItemOutcome.PENDING, "shutdown_confirmed": False, "retryable": True},
            {"session_id": "s3", "outcome": BulkItemOutcome.FAILED, "reason": "timeout", "retryable": True},
            {"session_id": "s4", "outcome": BulkItemOutcome.FAILED, "reason": "forbidden", "retryable": False},
        ],
        now=now + timedelta(seconds=2),
    )
    assert updated == 3

    counts = repo.get_counts(op.id)
    assert counts == {
        BulkItemOutcome.COMPLETED: 1,
        BulkItemOutcome.PENDING: 1,
        BulkItemOutcome.SKIPPED: 1,
        BulkItemOutcome.FAILED: 2,
    }


def test_list_items_zero_indexed_paging_and_outcome_filter(repo):
    op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=5,
        ineligible_count=0,
        items=[
            {
                "session_id": f"s-{i}",
                "eligible": True,
                "outcome": BulkItemOutcome.COMPLETED if i < 3 else BulkItemOutcome.FAILED,
            }
            for i in range(5)
        ],
    )

    page0, total = repo.list_items(op.id, page=0, per_page=2)
    assert total == 5
    # Unfinished-first ordering: failed (s-3, s-4) before completed (s-0, s-1, s-2)
    assert [i.session_id for i in page0] == ["s-3", "s-4"]

    page1, total = repo.list_items(op.id, page=1, per_page=2)
    assert total == 5
    assert [i.session_id for i in page1] == ["s-0", "s-1"]

    page2, total = repo.list_items(op.id, page=2, per_page=2)
    assert total == 5
    assert [i.session_id for i in page2] == ["s-2"]

    page3, total = repo.list_items(op.id, page=3, per_page=2)
    assert total == 5
    assert page3 == []

    failed_items, failed_total = repo.list_items(op.id, page=0, per_page=10, outcome=BulkItemOutcome.FAILED)
    assert failed_total == 2
    assert [i.session_id for i in failed_items] == ["s-3", "s-4"]


def test_retryable_items_returns_pending_null_and_retryable_failed_only(repo):
    op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=6,
        ineligible_count=0,
        items=[
            {"session_id": "s-completed", "eligible": True, "outcome": BulkItemOutcome.COMPLETED, "retryable": False},
            {"session_id": "s-pending", "eligible": True, "outcome": BulkItemOutcome.PENDING, "retryable": False},
            {"session_id": "s-unprocessed", "eligible": True, "outcome": None, "retryable": False},
            {"session_id": "s-failed-retry", "eligible": True, "outcome": BulkItemOutcome.FAILED, "retryable": True},
            {"session_id": "s-failed-perm", "eligible": True, "outcome": BulkItemOutcome.FAILED, "retryable": False},
            {"session_id": "s-skipped", "eligible": False, "outcome": BulkItemOutcome.SKIPPED, "retryable": False},
        ],
    )

    retryable = repo.retryable_items(op.id)
    assert [item.session_id for item in retryable] == ["s-failed-retry", "s-pending", "s-unprocessed"]


def test_claim_retry_is_single_winner_and_enforces_status_actor_and_expiry(repo):
    now = datetime(2026, 12, 23, 12, 0, 0)
    op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=1,
        ineligible_count=0,
        items=[{"session_id": "s-1", "eligible": True}],
        expires_at=now + timedelta(minutes=10),
        now=now,
    )

    # Cannot retry while PREVIEWED
    assert repo.claim_retry(op.id, "admin-1", now=now + timedelta(seconds=1)) is False

    # Transition to EXECUTING -> cannot retry while EXECUTING
    assert repo.claim_execution(op.id, "admin-1", now=now + timedelta(seconds=2)) is True
    assert repo.claim_retry(op.id, "admin-1", now=now + timedelta(seconds=3)) is False

    # Finish -> EXECUTED
    assert repo.finish_execution(op.id, now=now + timedelta(seconds=4)) is True

    # Wrong actor / expired (past extended 24h execution TTL) cannot claim retry
    assert repo.claim_retry(op.id, "other-admin", now=now + timedelta(seconds=5)) is False
    assert repo.claim_retry(op.id, "admin-1", now=now + timedelta(hours=24, seconds=2)) is False

    # Concurrent retry claims: single winner
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: repo.claim_retry(op.id, "admin-1", now=now + timedelta(seconds=6)),
                range(4),
            )
        )
    assert results.count(True) == 1
    assert results.count(False) == 3
    assert repo.get_operation(op.id).status == BulkOperationStatus.EXECUTING


def test_prune_expired_deletes_expired_operations_and_items_in_batches(engine, repo):
    now = datetime(2026, 12, 23, 12, 0, 0)
    expired_ids = []
    for i in range(5):
        op = repo.create_operation(
            actor_user_id="admin-1",
            action="stop",
            scope="selected",
            eligible_count=1,
            ineligible_count=0,
            items=[{"session_id": f"exp-{i}", "eligible": True}],
            expires_at=now - timedelta(minutes=i),
            now=now - timedelta(hours=1),
        )
        expired_ids.append(op.id)

    live_op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=1,
        ineligible_count=0,
        items=[{"session_id": "live-1", "eligible": True}],
        expires_at=now + timedelta(minutes=5),
        now=now,
    )
    no_expiry_op = repo.create_operation(
        actor_user_id="admin-1",
        action="revoke",
        scope="selected",
        eligible_count=1,
        ineligible_count=0,
        items=[{"session_id": "forever-1", "eligible": True}],
        expires_at=None,
        now=now,
    )

    pruned = repo.prune_expired(now=now, batch_size=2)
    assert pruned == 5

    for op_id in expired_ids:
        assert repo.get_operation(op_id) is None

    assert repo.get_operation(live_op.id) is not None
    assert repo.get_operation(no_expiry_op.id) is not None

    with Session(engine) as db:
        remaining_items = list(db.exec(select(CodeMinionsBulkOperationItem)).all())
    assert {item.session_id for item in remaining_items} == {"live-1", "forever-1"}


def _load_migration(path: Path = MIGRATION_PATH, name: str = "b8e4f2a1c9d0_migration"):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_creates_bulk_tables_and_indexes_transactionally_and_downgrades():
    migration = _load_migration(MIGRATION_PATH, "b8e4f2a1c9d0_migration")
    assert migration.revision == "b8e4f2a1c9d0"
    assert migration.down_revision == "e19280a1b2c3"

    expected_session_indexes = {
        "ix_codeminions_sessions_project_created_at_id",
        "ix_codeminions_sessions_user_id_created_at_id",
        "ix_codeminions_sessions_created_at_id",
    }
    expected_snapshot_indexes = {
        "ix_codeminions_session_snapshots_session_id_taken_at_id",
        "ix_codeminions_session_snapshots_taken_at_id",
    }

    eng = constrained_sqlite_engine()
    try:
        SQLModel.metadata.create_all(
            eng,
            tables=[CodeMinionsSession.__table__, CodeMinionsSessionSnapshot.__table__],
        )

        with eng.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                migration.upgrade()

        insp = inspect(eng)
        table_names = set(insp.get_table_names())
        assert BULK_OPERATIONS_TABLE in table_names
        assert BULK_OPERATION_ITEMS_TABLE in table_names
        bulk_op_columns = {col["name"] for col in insp.get_columns(BULK_OPERATIONS_TABLE)}
        assert "lease_expires_at" in bulk_op_columns

        session_indexes = {idx["name"] for idx in insp.get_indexes("codeminions_sessions")}
        snapshot_indexes = {idx["name"] for idx in insp.get_indexes("codeminions_session_snapshots")}
        assert expected_session_indexes.issubset(session_indexes)
        assert expected_snapshot_indexes.issubset(snapshot_indexes)

        with eng.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                migration.downgrade()

        insp_after = inspect(eng)
        table_names_after = set(insp_after.get_table_names())
        assert BULK_OPERATIONS_TABLE not in table_names_after
        assert BULK_OPERATION_ITEMS_TABLE not in table_names_after

        session_indexes_after = {idx["name"] for idx in insp_after.get_indexes("codeminions_sessions")}
        snapshot_indexes_after = {idx["name"] for idx in insp_after.get_indexes("codeminions_session_snapshots")}
        assert expected_session_indexes.isdisjoint(session_indexes_after)
        assert expected_snapshot_indexes.isdisjoint(snapshot_indexes_after)
    finally:
        eng.dispose()


def test_migration_postgresql_ddl_keeps_indexes_transactional_without_autocommit_or_concurrently():
    import io

    migration = _load_migration(MIGRATION_PATH, "b8e4f2a1c9d0_migration")

    up_buf = io.StringIO()
    up_ctx = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": up_buf},
    )
    with Operations.context(up_ctx):
        migration.upgrade()
    up_sql = up_buf.getvalue()
    assert "SET LOCAL lock_timeout = '5s'" in up_sql
    assert "lease_expires_at" in up_sql
    assert "CONCURRENTLY" not in up_sql
    assert up_sql.count("CREATE INDEX IF NOT EXISTS") == 5
    assert "created_at DESC" in up_sql
    assert "taken_at DESC" in up_sql
    assert "id DESC" in up_sql

    down_buf = io.StringIO()
    down_ctx = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": down_buf},
    )
    with Operations.context(down_ctx):
        migration.downgrade()
    down_sql = down_buf.getvalue()
    assert "CONCURRENTLY" not in down_sql
    assert down_sql.count("DROP INDEX IF EXISTS") == 5


def test_counts_include_null_as_pending_and_lease_reclaim_and_active_list(repo):
    now = datetime(2026, 12, 23, 12, 0, 0)
    op = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=2,
        ineligible_count=0,
        items=[
            {"session_id": "s-null", "eligible": True, "outcome": None},
            {"session_id": "s-done", "eligible": True, "outcome": BulkItemOutcome.COMPLETED},
        ],
        expires_at=now + timedelta(minutes=30),
        now=now,
    )
    assert repo.get_counts(op.id) == {
        BulkItemOutcome.COMPLETED: 1,
        BulkItemOutcome.PENDING: 1,
        BulkItemOutcome.SKIPPED: 0,
        BulkItemOutcome.FAILED: 0,
    }

    assert repo.claim_execution(op.id, "admin-1", now=now, lease_ttl_s=60.0) is True
    claimed = repo.get_operation(op.id)
    assert claimed is not None
    assert claimed.lease_expires_at == now + timedelta(seconds=60)
    assert claimed.expires_at == now + timedelta(hours=24)

    # Stale lease cannot be claimed before expiry, CAN be reclaimed after expiry
    assert repo.claim_retry(op.id, "admin-1", now=now + timedelta(seconds=30)) is False
    reclaimed = repo.reclaim_expired_leases(now=now + timedelta(seconds=61))
    assert reclaimed == 1
    after = repo.get_operation(op.id)
    assert after is not None
    assert after.status == BulkOperationStatus.EXECUTED
    assert after.lease_expires_at is None
    items, _ = repo.list_items(op.id)
    assert items[0].session_id == "s-null"
    assert items[0].outcome == BulkItemOutcome.PENDING
    assert items[0].retryable is True

    active = repo.list_active_for_actor("admin-1", now=now + timedelta(seconds=62), active_only=True)
    assert [a.id for a in active] == [op.id]

    # Supersede previewed
    p1 = repo.create_operation(
        actor_user_id="admin-1",
        action="stop",
        scope="selected",
        eligible_count=1,
        ineligible_count=0,
        items=[{"session_id": "s-x", "eligible": True}],
        now=now,
    )
    assert repo.supersede_previewed("admin-1", "stop", "selected") == 1
    assert repo.get_operation(p1.id) is None


def test_promote_confirmed_pending_items_handles_retryable_failed_for_stop_and_revoke():
    from codemie.rest_api.models.codeminions import (
        BINDING_KIND_SESSION,
        CodeMinionsBinding,
        SessionState,
    )

    eng = constrained_sqlite_engine()
    try:
        SQLModel.metadata.create_all(
            eng,
            tables=[
                CodeMinionsBulkOperation.__table__,
                CodeMinionsBulkOperationItem.__table__,
                CodeMinionsSession.__table__,
                CodeMinionsSessionSnapshot.__table__,
                CodeMinionsBinding.__table__,
            ],
        )
        repo = CodeMinionsBulkRepository(engine=eng)
        now = datetime(2026, 12, 23, 12, 0, 0)

        with Session(eng) as db:
            db.add(
                CodeMinionsSession(
                    id="s-stop-pending",
                    user_id="u1",
                    task="t",
                    configuration={},
                    state=SessionState.STOPPED.value,
                )
            )
            db.add(
                CodeMinionsSession(
                    id="s-stop-failed-retry",
                    user_id="u1",
                    task="t",
                    configuration={},
                    state=SessionState.STOPPED.value,
                )
            )
            db.add(
                CodeMinionsSession(
                    id="s-stop-failed-perm",
                    user_id="u1",
                    task="t",
                    configuration={},
                    state=SessionState.STOPPED.value,
                )
            )
            db.add(
                CodeMinionsSession(
                    id="s-stop-open-binding",
                    user_id="u1",
                    task="t",
                    configuration={},
                    state=SessionState.STOPPED.value,
                )
            )
            db.flush()
            db.add(
                CodeMinionsBinding(
                    session_id="s-stop-open-binding",
                    kind=BINDING_KIND_SESSION,
                    actor_name="act-open",
                    actor_uid="uid-open",
                    token_enc="tok",
                    ended_at=None,
                )
            )
            db.add(
                CodeMinionsSession(
                    id="s-revoke-confirmed",
                    user_id="u1",
                    task="t",
                    configuration={},
                    state=SessionState.STOPPED.value,
                    revoked=True,
                    revoked_at=now,
                )
            )
            db.add(
                CodeMinionsSession(
                    id="s-revoke-not-revoked",
                    user_id="u1",
                    task="t",
                    configuration={},
                    state=SessionState.STOPPED.value,
                    revoked=False,
                    revoked_at=None,
                )
            )
            db.commit()

        stop_op = repo.create_operation(
            actor_user_id="admin-1",
            action="stop",
            scope="selected",
            eligible_count=4,
            ineligible_count=0,
            items=[
                {
                    "session_id": "s-stop-pending",
                    "eligible": True,
                    "outcome": BulkItemOutcome.PENDING,
                    "retryable": True,
                },
                {
                    "session_id": "s-stop-failed-retry",
                    "eligible": True,
                    "outcome": BulkItemOutcome.FAILED,
                    "reason": "actor_delete_failed",
                    "retryable": True,
                },
                {
                    "session_id": "s-stop-failed-perm",
                    "eligible": True,
                    "outcome": BulkItemOutcome.FAILED,
                    "reason": "forbidden",
                    "retryable": False,
                },
                {
                    "session_id": "s-stop-open-binding",
                    "eligible": True,
                    "outcome": BulkItemOutcome.FAILED,
                    "reason": "actor_delete_failed",
                    "retryable": True,
                },
            ],
            now=now,
        )
        promoted_stop = repo.promote_confirmed_pending_items(stop_op.id, now=now + timedelta(seconds=5))
        assert promoted_stop == 2
        stop_items = {item.session_id: item for item in repo.list_items(stop_op.id, page=0, per_page=10)[0]}
        assert stop_items["s-stop-pending"].outcome == BulkItemOutcome.COMPLETED
        assert stop_items["s-stop-failed-retry"].outcome == BulkItemOutcome.COMPLETED
        assert stop_items["s-stop-failed-retry"].shutdown_confirmed is True
        assert stop_items["s-stop-failed-retry"].retryable is False
        assert stop_items["s-stop-failed-perm"].outcome == BulkItemOutcome.FAILED
        assert stop_items["s-stop-open-binding"].outcome == BulkItemOutcome.FAILED

        revoke_op = repo.create_operation(
            actor_user_id="admin-1",
            action="revoke",
            scope="selected",
            eligible_count=2,
            ineligible_count=0,
            items=[
                {
                    "session_id": "s-revoke-confirmed",
                    "eligible": True,
                    "outcome": BulkItemOutcome.FAILED,
                    "reason": "actor_delete_failed",
                    "retryable": True,
                },
                {
                    "session_id": "s-revoke-not-revoked",
                    "eligible": True,
                    "outcome": BulkItemOutcome.FAILED,
                    "reason": "provider_unavailable",
                    "retryable": True,
                },
            ],
            now=now,
        )
        promoted_revoke = repo.promote_confirmed_pending_items(revoke_op.id, now=now + timedelta(seconds=5))
        assert promoted_revoke == 1
        revoke_items = {item.session_id: item for item in repo.list_items(revoke_op.id, page=0, per_page=10)[0]}
        assert revoke_items["s-revoke-confirmed"].outcome == BulkItemOutcome.COMPLETED
        assert revoke_items["s-revoke-confirmed"].shutdown_confirmed is True
        assert revoke_items["s-revoke-confirmed"].retryable is False
        assert revoke_items["s-revoke-not-revoked"].outcome == BulkItemOutcome.FAILED
    finally:
        eng.dispose()


def test_list_active_for_actor_scopes_by_allowed_projects():
    eng = constrained_sqlite_engine()
    try:
        SQLModel.metadata.create_all(
            eng,
            tables=[
                CodeMinionsBulkOperation.__table__,
                CodeMinionsBulkOperationItem.__table__,
                CodeMinionsSession.__table__,
                CodeMinionsSessionSnapshot.__table__,
            ],
        )
        repo = CodeMinionsBulkRepository(engine=eng)
        now = datetime(2026, 12, 23, 12, 0, 0)

        with Session(eng) as db:
            db.add(CodeMinionsSession(id="s-a-done", user_id="u1", project="proj-a", task="t", configuration={}))
            db.add(CodeMinionsSession(id="s-a-pend", user_id="u1", project="proj-a", task="t", configuration={}))
            db.add(CodeMinionsSession(id="s-b-fail", user_id="u1", project="proj-b", task="t", configuration={}))
            db.add(CodeMinionsSession(id="s-b-only", user_id="u1", project="proj-b", task="t", configuration={}))
            db.commit()

        # Mixed-project op: visible proj-a target completed, only removed proj-b target failed.
        mixed_op = repo.create_operation(
            actor_user_id="admin-1",
            action="stop",
            scope="selected",
            eligible_count=2,
            ineligible_count=0,
            items=[
                {"session_id": "s-a-done", "eligible": True, "outcome": BulkItemOutcome.COMPLETED},
                {"session_id": "s-b-fail", "eligible": True, "outcome": BulkItemOutcome.FAILED, "retryable": True},
            ],
            now=now,
        )
        assert repo.claim_execution(mixed_op.id, "admin-1", now=now) is True
        assert repo.finish_execution(mixed_op.id, now=now) is True

        # Active op with visible unfinished item in proj-a.
        visible_active_op = repo.create_operation(
            actor_user_id="admin-1",
            action="stop",
            scope="selected",
            eligible_count=1,
            ineligible_count=0,
            items=[{"session_id": "s-a-pend", "eligible": True, "outcome": BulkItemOutcome.PENDING}],
            now=now + timedelta(seconds=1),
        )
        assert repo.claim_execution(visible_active_op.id, "admin-1", now=now + timedelta(seconds=1)) is True
        assert repo.finish_execution(visible_active_op.id, now=now + timedelta(seconds=1)) is True

        # Executing op whose items all belong to removed proj-b.
        hidden_exec_op = repo.create_operation(
            actor_user_id="admin-1",
            action="stop",
            scope="selected",
            eligible_count=1,
            ineligible_count=0,
            items=[{"session_id": "s-b-only", "eligible": True, "outcome": None}],
            now=now + timedelta(seconds=2),
        )
        assert repo.claim_execution(hidden_exec_op.id, "admin-1", now=now + timedelta(seconds=2)) is True

        check_at = now + timedelta(seconds=5)
        # Empty allowed_projects immediately returns []
        assert repo.list_active_for_actor("admin-1", now=check_at, allowed_projects=frozenset()) == []

        # Scoped to proj-a, active_only=True: excludes mixed_op (only proj-b unfinished) and hidden_exec_op
        scoped_active = repo.list_active_for_actor(
            "admin-1", now=check_at, active_only=True, allowed_projects=frozenset({"proj-a"})
        )
        assert [op.id for op in scoped_active] == [visible_active_op.id]

        # Scoped to proj-a, active_only=False: includes ops with visible items, excludes hidden_exec_op
        scoped_all = repo.list_active_for_actor(
            "admin-1", now=check_at, active_only=False, allowed_projects=frozenset({"proj-a"})
        )
        assert [op.id for op in scoped_all] == [visible_active_op.id, mixed_op.id]

        # Unscoped (global): returns all 3
        unscoped = repo.list_active_for_actor("admin-1", now=check_at, active_only=True, allowed_projects=None)
        assert [op.id for op in unscoped] == [hidden_exec_op.id, visible_active_op.id, mixed_op.id]
    finally:
        eng.dispose()


def test_retryable_items_scopes_by_allowed_projects():
    eng = constrained_sqlite_engine()
    try:
        SQLModel.metadata.create_all(
            eng,
            tables=[
                CodeMinionsBulkOperation.__table__,
                CodeMinionsBulkOperationItem.__table__,
                CodeMinionsSession.__table__,
                CodeMinionsSessionSnapshot.__table__,
            ],
        )
        repo = CodeMinionsBulkRepository(engine=eng)
        now = datetime(2026, 12, 23, 12, 0, 0)

        with Session(eng) as db:
            db.add(CodeMinionsSession(id="s-a-fail", user_id="u1", project="proj-a", task="t", configuration={}))
            db.add(CodeMinionsSession(id="s-a-done", user_id="u1", project="proj-a", task="t", configuration={}))
            db.add(CodeMinionsSession(id="s-b-pend", user_id="u1", project="proj-b", task="t", configuration={}))
            db.commit()

        op = repo.create_operation(
            actor_user_id="admin-1",
            action="stop",
            scope="selected",
            eligible_count=3,
            ineligible_count=0,
            items=[
                {"session_id": "s-a-fail", "eligible": True, "outcome": BulkItemOutcome.FAILED, "retryable": True},
                {"session_id": "s-a-done", "eligible": True, "outcome": BulkItemOutcome.COMPLETED, "retryable": False},
                {"session_id": "s-b-pend", "eligible": True, "outcome": BulkItemOutcome.PENDING, "retryable": True},
            ],
            now=now,
        )

        assert repo.retryable_items(op.id, allowed_projects=frozenset()) == []
        assert [item.session_id for item in repo.retryable_items(op.id, allowed_projects=frozenset({"proj-a"}))] == [
            "s-a-fail"
        ]
        assert [item.session_id for item in repo.retryable_items(op.id, allowed_projects=None)] == [
            "s-a-fail",
            "s-b-pend",
        ]
    finally:
        eng.dispose()
