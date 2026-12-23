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

"""The stop-position and restore-source tests of the CodeMinions session repository re-run on PostgreSQL (BIGINT ``transcript_seq``).

Bodies and the ``repo`` fixture come from the sqlite module; only ``engine`` differs. ``current_caller_snapshot`` is
tested here only: its SELECT (``json_agg``, a lateral ``jsonb_array_elements_text``) runs on PostgreSQL alone.
"""

from __future__ import annotations

import os
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import Enum, create_engine, event, inspect, text
from sqlalchemy.schema import CreateTable
from sqlmodel import Session

from codemie.rest_api.models.codeminions import CodeMinionsBinding, CodeMinionsSession, utcnow
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.models.user_management import UserDB, UserKnowledgeBase, UserProject
from codemie_tools.base.models import CredentialTypes
from tests.codemie.repository import test_codeminions_session_repository as cases

pytestmark = pytest.mark.skipif(
    not os.environ.get("HOSTED_TEST_DATABASE_URL"),
    reason="Set HOSTED_TEST_DATABASE_URL to an isolated PostgreSQL database",
)


@pytest.fixture
def engine():
    engine = create_engine(os.environ["HOSTED_TEST_DATABASE_URL"])
    with engine.begin() as conn:  # the lock keeps parallel workers from racing on a fresh database
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_session_repository_pg'))"))
        for table in cases.TABLES:
            table.create(conn, checkfirst=True)
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def one_session_test_at_a_time(engine):
    """The tests share fixed actor names, so tests of parallel workers would collide; hold a test-only advisory lock
    (on its own connection) for the length of each test and leave the tables empty after it."""
    with engine.connect() as conn:
        conn.execute(text("SELECT pg_advisory_lock(hashtext('codeminions_session_repository_pg_test'))"))
        with engine.begin() as clean:
            for table in reversed(cases.TABLES):
                clean.execute(table.delete())
        yield
        with engine.begin() as clean:
            for table in reversed(cases.TABLES):
                clean.execute(table.delete())
        conn.execute(text("SELECT pg_advisory_unlock(hashtext('codeminions_session_repository_pg_test'))"))


repo = cases.repo
test_accept_reply_records_the_stop_position_beside_the_checkpoint = (
    cases.test_accept_reply_records_the_stop_position_beside_the_checkpoint
)
test_accept_reply_without_stop_position_leaves_it_empty = cases.test_accept_reply_without_stop_position_leaves_it_empty
test_newest_restorable_without_a_stop_row_is_the_newest_ready_row = (
    cases.test_newest_restorable_without_a_stop_row_is_the_newest_ready_row
)
test_newest_restorable_takes_the_newest_ready_row_of_any_reason = (
    cases.test_newest_restorable_takes_the_newest_ready_row_of_any_reason
)
test_newest_restorable_after_a_failed_stop_row_is_the_older_ready_row = (
    cases.test_newest_restorable_after_a_failed_stop_row_is_the_older_ready_row
)
test_newest_restorable_falls_back_to_an_older_ready_row_once_newer_ones_are_deleted = (
    cases.test_newest_restorable_falls_back_to_an_older_ready_row_once_newer_ones_are_deleted
)
test_newest_restorable_breaks_a_taken_at_tie_by_id = cases.test_newest_restorable_breaks_a_taken_at_tie_by_id
test_retry_checkpoint_moves_the_step_to_the_new_control_row = (
    cases.test_retry_checkpoint_moves_the_step_to_the_new_control_row
)
test_retry_checkpoint_of_a_message_that_is_not_the_step_message_writes_nothing = (
    cases.test_retry_checkpoint_of_a_message_that_is_not_the_step_message_writes_nothing
)
test_checkpoint_step_session_ids_picks_sessions_in_the_state_with_a_checkpoint_step_in_host = (
    cases.test_checkpoint_step_session_ids_picks_sessions_in_the_state_with_a_checkpoint_step_in_host
)


# --- current_caller_snapshot: the gateway's one read (json_agg and the lateral join are PostgreSQL-only) ----------

# Parents first: user_projects and user_knowledge_bases reference users. Knowledge bases are written so the read
# can be shown to leave them out.
CALLER_TABLES = [
    UserDB.__table__,
    UserProject.__table__,
    UserKnowledgeBase.__table__,
    Settings.__table__,
]


@pytest.fixture
def caller_tables(engine):
    # Tables only, no indexes: the Settings model declares two indexes named ix_settings_project_name (production
    # builds the table through alembic), so metadata-based creation would fail on the second one. CreateTable does not
    # create the PostgreSQL ENUM types the columns use, so those are created first.
    with engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('codeminions_session_repository_pg'))"))
        for table in CALLER_TABLES:
            for column in table.columns:
                if isinstance(column.type, Enum):
                    column.type.create(conn, checkfirst=True)
            if not inspect(conn).has_table(table.name, schema=table.schema):
                conn.execute(CreateTable(table))
    yield
    with engine.begin() as clean:
        for table in reversed(CALLER_TABLES):
            clean.execute(table.delete())


@pytest.fixture
def statements(engine):
    """Every statement the engine runs with the row count it returned, as ``(sql, rowcount)``."""
    seen: list[tuple[str, int]] = []

    def after(conn, cursor, statement, *args):
        seen.append((statement, cursor.rowcount))

    event.listen(engine, "after_cursor_execute", after)
    yield seen
    event.remove(engine, "after_cursor_execute", after)


def _add(engine, *rows) -> None:
    with Session(engine) as db:
        for row in rows:
            db.add(row)
            db.flush()
        db.commit()


def _owner_with_session(engine, tag: str, work_ids: list[str], memberships: int = 3, **user_fields) -> str:
    """An owner with ``memberships`` projects and two knowledge bases, a ``work`` session holding ``work_ids`` (plus
    one setup setting that must not be read) and its current binding ``actor-<tag>`` / ``uid-1``."""
    user_id = f"owner-{tag}"
    user = UserDB(id=user_id, username=user_id, email=f"{user_id}@example.com", **user_fields)
    projects = [
        UserProject(user_id=user_id, project_name=f"p{i}-{tag}", is_project_admin=i == 0, is_default=i == 1)
        for i in range(memberships)
    ]
    kbs = [UserKnowledgeBase(user_id=user_id, kb_name=f"kb{i}-{tag}") for i in range(2)]
    session = CodeMinionsSession(
        size="standard",
        user_id=user_id,
        task="t",
        phase="work",
        state="work",
        project=f"p0-{tag}",
        setting_ids={"setup": [f"setup-{tag}"], "work": work_ids},
        public_hosts={"setup": ["npm"], "work": ["npm", "pip"]},
    )
    session_id = session.id  # assigned at construction; _add's commit expires and detaches the instance
    settings = [_setting(setting_id, user_id) for setting_id in [*work_ids, f"setup-{tag}"]]
    _add(engine, user, *projects, *kbs, session, *settings)
    _add(engine, CodeMinionsBinding(session_id=session_id, actor_name=f"actor-{tag}", actor_uid="uid-1"))
    return session_id


def _setting(setting_id: str, user_id: str) -> Settings:
    return Settings(
        id=setting_id,
        user_id=user_id,
        project_name="proj",
        alias=setting_id,
        credential_type=CredentialTypes.GIT,
        credential_values=[
            CredentialValues(key="url", value="https://git.example.com"),
            CredentialValues(key="provider", value="gitlab"),  # the URL alone names no git product
            CredentialValues(key="token", value=f"enc-{setting_id}"),
        ],
        setting_type=SettingType.USER,
    )


def _selects(statements) -> list[tuple[str, int]]:
    return [(sql, rows) for sql, rows in statements if sql.lstrip().upper().startswith("SELECT")]


def test_current_caller_snapshot_is_one_statement_with_one_row_per_phase_setting(
    engine, repo, caller_tables, statements
):
    tag = uuid4().hex[:12]
    work_ids = [f"w1-{tag}", f"w2-{tag}"]
    session_id = _owner_with_session(engine, tag, work_ids)
    statements.clear()

    rows = repo.current_caller_snapshot(f"actor-{tag}", "uid-1")

    assert len(statements) == 1
    assert _selects(statements)[0][1] <= max(1, len(work_ids))
    assert rows.session.id == session_id and rows.binding.actor_name == f"actor-{tag}"
    assert rows.user is not None and rows.has_user_row is True
    assert [m.project_name for m in rows.memberships] == [f"p0-{tag}", f"p1-{tag}", f"p2-{tag}"]
    assert [(m.is_project_admin, m.is_default) for m in rows.memberships] == [
        (True, False),
        (False, True),
        (False, False),
    ]
    assert not hasattr(rows, "knowledge_bases")  # the owner has two, never read on this path
    assert [s.id for s in rows.settings] == work_ids
    # Detached and fully loaded: reading every column after the session closed runs no statement.
    statements.clear()
    assert rows.session.public_hosts == {"setup": ["npm"], "work": ["npm", "pip"]}  # in the same one statement
    for setting in rows.settings:
        assert inspect(setting).detached
        assert setting.credential("token") == f"enc-{setting.id}"
        assert (setting.user_id, setting.project_name, setting.setting_type) == (rows.session.user_id, "proj", "user")
    assert statements == []


@pytest.mark.asyncio
async def test_resolved_pat_read_decides_and_releases_on_the_one_statement(
    engine, repo, caller_tables, statements, monkeypatch
):
    """AC7: `setting_access_cause` (scope, user and project settings, `Ability` READ), the resolver and the PAT release
    all run on the detached rows of the one read; the statement counter stays at 1."""
    from codemie.configs import config
    from codemie.rest_api.models.codeminions import SessionPhase
    from codemie.service.codeminions.sessions.callers import snapshot_from_rows
    from codemie.service.integration_credentials import releaser as releaser_module
    from codemie.service.integration_credentials.resolver import IntegrationResolver, ResolvedIntegration
    from codemie.service.integration_credentials.setting_access import setting_access_cause
    from codemie.service.integration_gateway.callers import Principal
    from codemie.service.integration_gateway.seams import CredentialHandle
    from codemie_integrations.values import CredentialFacts, CredentialPlan

    class Encryption:
        def decrypt(self, data: str) -> str:
            return data.removeprefix("enc-")

    class Factory:
        def get_current_encryption_service(self):
            return Encryption()

    monkeypatch.setattr(config, "ENV", "dev")
    monkeypatch.setattr(releaser_module, "EncryptionFactory", Factory)
    tag = uuid4().hex[:12]
    work_ids = [f"w1-{tag}", f"w2-{tag}"]
    _owner_with_session(engine, tag, work_ids)
    with engine.begin() as conn:  # the second setting is a project setting of the session's project
        conn.execute(
            Settings.__table__.update()
            .where(Settings.__table__.c.id == work_ids[1])
            .values(setting_type="project", project_name=f"p0-{tag}", user_id="someone-else")
        )
    statements.clear()

    snapshot = snapshot_from_rows(repo.current_caller_snapshot(f"actor-{tag}", "uid-1"))
    caller = snapshot.caller
    principal = Principal(caller.user_id, caller.project)
    released = []
    for setting_id in caller.setting_ids[SessionPhase.WORK.value]:
        row = snapshot.settings[setting_id]
        assert setting_access_cause(None, row, principal, snapshot.user) is None
        resolved = IntegrationResolver().resolve_row(setting_id, row, principal.user_id)
        assert isinstance(resolved, ResolvedIntegration)
        handle = CredentialHandle(setting_id, resolved.api, row)
        facts = CredentialFacts(method="GET", path=f"{resolved.api.upstream().base_path}/g/r.git/info/refs")
        released.append(await releaser_module.CodeMieReleaser().release(principal, handle, facts))

    assert released == [CredentialPlan.basic("oauth2", i) for i in work_ids]
    assert len(statements) == 1


def test_current_caller_snapshot_without_phase_settings_is_one_row(engine, repo, caller_tables, statements):
    tag = uuid4().hex[:12]
    _owner_with_session(engine, tag, [], memberships=5)
    statements.clear()

    rows = repo.current_caller_snapshot(f"actor-{tag}", "uid-1")

    assert [rowcount for _, rowcount in _selects(statements)] == [1]
    assert rows.settings == () and len(rows.memberships) == 5


def test_current_caller_snapshot_skips_a_phase_setting_that_is_gone(engine, repo, caller_tables):
    tag = uuid4().hex[:12]
    _owner_with_session(engine, tag, [f"w1-{tag}"])
    with engine.begin() as conn:
        conn.execute(Settings.__table__.delete().where(Settings.__table__.c.id == f"w1-{tag}"))

    rows = repo.current_caller_snapshot(f"actor-{tag}", "uid-1")

    assert rows is not None and rows.settings == ()


def test_current_caller_snapshot_of_an_inactive_owner_has_the_row_but_no_user(engine, repo, caller_tables):
    tag = uuid4().hex[:12]
    _owner_with_session(engine, tag, [], is_active=False)

    rows = repo.current_caller_snapshot(f"actor-{tag}", "uid-1")

    assert rows.user is None and rows.has_user_row is True


def test_current_caller_snapshot_answers_only_for_the_current_binding(engine, repo, caller_tables):
    tag = uuid4().hex[:12]
    session_id = _owner_with_session(engine, tag, [])
    _add(
        engine,
        CodeMinionsBinding(
            session_id=session_id,
            actor_name=f"new-{tag}",
            actor_uid="uid-2",
            created_at=utcnow() + timedelta(seconds=1),
        ),
    )

    assert repo.current_caller_snapshot(f"actor-{tag}", "uid-1") is None
    assert repo.current_caller_snapshot(f"new-{tag}", "uid-1") is None
    assert repo.current_caller_snapshot(f"new-{tag}", "uid-2").binding.actor_name == f"new-{tag}"


test_transition_into_resuming_retires_the_channel_position = (
    cases.test_transition_into_resuming_retires_the_channel_position
)
test_leaving_resuming_does_not_move_the_retire_mark = cases.test_leaving_resuming_does_not_move_the_retire_mark
