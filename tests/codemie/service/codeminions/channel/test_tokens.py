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

"""Channel tokens: generation, sealing, the decrypt cache, and how bindings get token and bound session id."""

from __future__ import annotations

import base64
import secrets

import pytest
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_session_repository import BindActor, CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsOutboxMessage,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    SnapshotReason,
    SnapshotRowState,
)
from codemie.rest_api.security.user import User
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.sessions.replace import ReplaceRequest
from codemie.service.codeminions.sessions.service import CodeMinionsSessionService, StartRequest
from codemie.service.codeminions.sessions.snapshots import SnapshotEngine
from codemie.service.encryption.encryption_factory import EncryptionFactory, EncryptionType
from tests.codemie.service.codeminions.sessions import conftest as sessions_conftest
from tests.codemie.sqlite_harness import constrained_sqlite_engine

pytestmark = pytest.mark.asyncio

fake_port = sessions_conftest.fake_port  # the sessions fakes, shared by name
fake_host = sessions_conftest.fake_host
fake_runtime = sessions_conftest.fake_runtime

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsOutboxMessage.__table__,
]
USER = User(id="admin-1", username="admin")


class FakeKms:
    """Reversible stand-in for a KMS service that counts decrypt calls."""

    def __init__(self) -> None:
        self.decrypts = 0

    def encrypt(self, data):
        return "kms:" + base64.b64encode(data[::-1].encode()).decode()

    def decrypt(self, data):
        self.decrypts += 1
        return base64.b64decode(data.removeprefix("kms:").encode()).decode()[::-1]


@pytest.fixture
def kms(monkeypatch):
    service = FakeKms()
    monkeypatch.setattr(EncryptionFactory, "get_current_encryption_service", classmethod(lambda cls: service))
    tokens.clear_cache()
    yield service
    tokens.clear_cache()


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def repo(engine):
    return CodeMinionsSessionRepository(engine=engine)


@pytest.fixture
def service(repo, fake_runtime, fake_host):
    return CodeMinionsSessionService(repo, fake_runtime, fake_host)


# --- tokens ---------------------------------------------------------------------------------------------------------


async def test_binding_token_is_stored_encrypted_and_decrypts_once(service, repo, kms, monkeypatch):
    generated = secrets.token_hex(16)
    monkeypatch.setattr(tokens, "new_token", lambda: generated)

    view = await service.start(USER, StartRequest("task", {}))

    stored = repo.binding(view.id).token_enc
    assert stored and stored != generated
    assert tokens.open_token(stored) == generated
    assert tokens.open_token(stored) == generated
    assert kms.decrypts == 1


def test_new_token_is_url_safe_and_unique():
    first, second = tokens.new_token(), tokens.new_token()
    assert first != second
    assert len(first) >= 43 and all(c.isalnum() or c in "-_" for c in first)


@pytest.mark.parametrize("kind", [EncryptionType.PLAIN_TEXT, EncryptionType.BASE64_ENCRYPTION])
def test_weak_encryption_warns_once(monkeypatch, kind, caplog):
    warnings: list[str] = []
    monkeypatch.setattr(tokens.logger, "warning", lambda message, *a, **k: warnings.append(message))
    monkeypatch.setattr(EncryptionFactory, "get_current_encryption_service_type", classmethod(lambda cls: kind))
    tokens._reset_weak_warning()

    tokens.warn_if_weak()
    tokens.warn_if_weak()

    assert len(warnings) == 1


def test_strong_encryption_does_not_warn(monkeypatch):
    warnings: list[str] = []
    monkeypatch.setattr(tokens.logger, "warning", lambda message, *a, **k: warnings.append(message))
    monkeypatch.setattr(
        EncryptionFactory, "get_current_encryption_service_type", classmethod(lambda cls: EncryptionType.GCP_ENCRYPTION)
    )
    tokens._reset_weak_warning()

    tokens.warn_if_weak()

    assert warnings == []


# --- bound session id -----------------------------------------------------------------------------------------------


async def test_plain_start_binds_its_own_session_id(service, repo, kms):
    view = await service.start(USER, StartRequest("task", {}))

    binding = repo.binding(view.id)
    assert binding.bound_session_id == view.id
    assert binding.source_snapshot_id is None


async def test_replace_copies_the_old_bindings_bound_id_with_a_fresh_token(repo, engine, kms, fake_runtime, fake_host):
    session = repo.insert_session(
        user_id="u-1",
        task="t",
        configuration={},
        actor_name="cm-old",
        token_enc="old-token",
        bound_session_id="bound-x",
    )
    binding = repo.binding(session.id)
    assert repo.bind_actor(session.id, BindActor(session.version, SessionState.STARTING, binding.id, "uid", None))
    current = repo.get(session.id)
    assert repo.transition(
        current.id,
        current.version,
        [SessionState.STARTING],
        SessionState.WORK,
        phase=SessionPhase.WORK,
        stop_reason="x",
    )
    current = repo.get(session.id)
    assert repo.transition(current.id, current.version, [SessionState.WORK], SessionState.RESUMING)
    row = _ready_row_for_replace(engine, session.id)

    engine_under_test = SnapshotEngine(repo, fake_runtime, fake_host)
    await engine_under_test.replace(session.id, ReplaceRequest(row, agent_allowed=False))

    new = repo.binding(session.id)
    assert new.id != binding.id
    assert new.bound_session_id == "bound-x"
    assert new.source_snapshot_id == row.id
    assert new.token_enc and new.token_enc != "old-token"


def _ready_row_for_replace(engine, session_id: str) -> CodeMinionsSessionSnapshot:
    row = CodeMinionsSessionSnapshot(
        session_id=session_id,
        tag_name="tag-src",
        template_name="tpl-src",
        reason=SnapshotReason.PHASE_SWITCH,
        state=SnapshotRowState.READY,
    )
    with Session(engine) as db:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row


# --- deleted rows drop the claimed token ----------------------------------------------------------------------------


async def test_deleting_a_row_clears_its_claimed_token(repo, engine):
    session = repo.insert_session(user_id="u-1", task="t", configuration={}, actor_name="cm-a")
    row = _ready_row_for_replace(engine, session.id)
    with Session(engine) as db:
        stored = db.get(CodeMinionsSessionSnapshot, row.id)
        stored.claimed_token_enc = "sealed"
        db.add(stored)
        db.commit()

    assert repo.set_row_state(row.id, SnapshotRowState.DELETED)

    assert repo.get_snapshot(row.id).claimed_token_enc is None


async def test_other_row_states_keep_the_claimed_token(repo, engine):
    session = repo.insert_session(user_id="u-1", task="t", configuration={}, actor_name="cm-a")
    row = _ready_row_for_replace(engine, session.id)
    with Session(engine) as db:
        stored = db.get(CodeMinionsSessionSnapshot, row.id)
        stored.claimed_token_enc = "sealed"
        db.add(stored)
        db.commit()

    assert repo.set_row_state(row.id, SnapshotRowState.READY)

    assert repo.get_snapshot(row.id).claimed_token_enc == "sealed"
