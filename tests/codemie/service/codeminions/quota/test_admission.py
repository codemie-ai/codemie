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

"""The admission gate and its seam in the session repository, on sqlite: counting, member versus project,
concurrency before quota, the no-project skip, key stability and what ``transition`` / ``insert_session`` hand to the gate."""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.configs import config
from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
from codemie.rest_api.models.codeminions import (
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsBinding,
    CodeMinionsSession,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
    utcnow,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.service.codeminions.quota.admission import gate, project_lock_key
from codemie.service.codeminions.quota.enforcement import exhausted_session_ids
from codemie.service.codeminions.quota.refusal import quota_refusal
from codemie.service.codeminions.quota.policy import SLOT_HOLDING_STATES, SizeFactors, limits_for
from codemie.service.codeminions.sessions.refusals import (
    MemberConcurrency,
    MemberQuota,
    ProjectConcurrency,
    ProjectQuota,
    TooManySessions,
)
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsComputeUsage.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
]
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
MONTH = datetime(2026, 12, 1, tzinfo=UTC)
LIMITS = limits_for("p")
USER_MAX = config.CODEMINIONS_USER_LIVE_MAX
HEAVY = SizeFactors(compute_coefficient=1, concurrency_weight=2)


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def roomy_ceiling(monkeypatch):
    """The per-user ceiling out of the way, for the tests of the project and member limits."""
    monkeypatch.setattr(config, "CODEMINIONS_USER_LIVE_MAX", 100)


@pytest.fixture
def db(engine):
    with Session(engine, expire_on_commit=False) as session:
        yield session


def _seed(db, *, project="p", user="u1", state=SessionState.WORK, binding=None) -> CodeMinionsSession:
    """A stored session; ``binding`` is None (no binding), "open" or "ended"."""
    row = CodeMinionsSession(
        size="standard",
        user_id=user,
        task="t",
        configuration={},
        project=project,
        state=state,
        phase=SessionPhase.SETUP if state == SessionState.STARTING else SessionPhase.WORK,
    )
    db.add(row)
    db.flush()
    if binding is not None:
        db.add(
            CodeMinionsBinding(
                session_id=row.id, actor_name=f"a-{row.id}", ended_at=utcnow() if binding == "ended" else None
            )
        )
    db.commit()
    return row


def _candidate(project="p", user="u1") -> CodeMinionsSession:
    return CodeMinionsSession(user_id=user, task="t", configuration={}, project=project, size="standard")


def _weighted(weight):
    return patch(
        "codemie.service.codeminions.quota.admission.size_factors",
        return_value=SizeFactors(compute_coefficient=1, concurrency_weight=weight),
    )


def _fill(db, count, *, project="p", users=("u1",), **kwargs):
    for i in range(count):
        _seed(db, project=project, user=users[i % len(users)], **kwargs)


def _use(db, user, seconds, *, project="p", month=MONTH):
    db.add(CodeMinionsComputeUsage(project=project, user_id=user, month_start=month, size="standard", seconds=seconds))
    db.commit()


pytestmark = pytest.mark.usefixtures("roomy_ceiling")


def test_member_quota_refusal_reads_usage_with_the_size_coefficient(db):
    _use(db, "u1", LIMITS.member_compute_seconds * 0.6)
    gate(db, _candidate(), NOW)
    with patch(
        "codemie.service.codeminions.quota.usage.size_factors",
        return_value=SizeFactors(compute_coefficient=2, concurrency_weight=1),
    ):
        with pytest.raises(MemberQuota):
            gate(db, _candidate(), NOW)


def test_admits_when_both_scopes_have_room(db):
    _fill(db, LIMITS.member_concurrency - 1)
    gate(db, _candidate(), NOW)


def test_member_cap_refuses_that_member_only(db):
    _fill(db, LIMITS.member_concurrency)
    with pytest.raises(MemberConcurrency) as exc:
        gate(db, _candidate(user="u1"), NOW)
    assert exc.value.reason == "member_concurrency_limit"
    gate(db, _candidate(user="u2"), NOW)


def test_project_cap_refuses_every_member(db):
    users = tuple(f"u{i}" for i in range(LIMITS.project_concurrency))
    _fill(db, LIMITS.project_concurrency, users=users)
    with pytest.raises(ProjectConcurrency):
        gate(db, _candidate(user="fresh"), NOW)


def test_other_project_does_not_count(db):
    _fill(db, LIMITS.member_concurrency, project="other")
    gate(db, _candidate(), NOW)


@pytest.mark.parametrize("state", [SessionState.STARTING, SessionState.SUSPENDING, SessionState.RESUMING])
def test_live_states_hold_a_slot(db, state):
    _fill(db, LIMITS.member_concurrency, state=state)
    with pytest.raises(MemberConcurrency):
        gate(db, _candidate(), NOW)


def test_parked_session_holds_no_slot(db):
    _fill(db, LIMITS.member_concurrency, state=SessionState.SUSPENDED, binding="ended")
    _fill(db, 1, state=SessionState.STOPPED, binding="ended")
    gate(db, _candidate(), NOW)


def test_open_binding_on_a_stopped_session_keeps_its_slot(db):
    _fill(db, LIMITS.member_concurrency, state=SessionState.STOPPED, binding="open")
    with pytest.raises(MemberConcurrency):
        gate(db, _candidate(), NOW)


def test_session_that_holds_its_slot_is_not_readmitted(db):
    own = _seed(db, state=SessionState.RESUMING)
    _fill(db, LIMITS.member_concurrency - 1)
    assert gate(db, own, NOW) is None


def test_stopped_session_with_open_binding_is_not_readmitted(db):
    own = _seed(db, state=SessionState.STOPPED, binding="open")
    _fill(db, LIMITS.member_concurrency - 1)
    gate(db, own, NOW)


def test_wake_of_a_suspended_session_at_an_exhausted_project_is_refused(db):
    own = _seed(db, state=SessionState.SUSPENDED, binding="ended")
    _use(db, "u2", LIMITS.project_compute_seconds)
    with pytest.raises(ProjectQuota):
        gate(db, own, NOW)


def test_wake_of_a_suspended_session_at_an_exhausted_member_quota_is_refused(db):
    own = _seed(db, state=SessionState.SUSPENDED, binding="ended")
    _use(db, "u1", LIMITS.member_compute_seconds)
    with pytest.raises(MemberQuota):
        gate(db, own, NOW)


def test_stopped_session_with_an_open_binding_reaches_the_quota_check(db):
    own = _seed(db, state=SessionState.STOPPED, binding="open")
    _use(db, "u1", LIMITS.member_compute_seconds)
    with pytest.raises(MemberQuota):
        gate(db, own, NOW)


def test_real_gate_refuses_a_wake_at_an_exhausted_quota_and_keeps_the_row(engine, db):
    parked = _seed(db, state=SessionState.SUSPENDED, binding="ended")
    _use(db, "u1", LIMITS.member_compute_seconds)
    db.close()
    repo = _repo(engine, gate)
    with pytest.raises(MemberQuota):
        repo.transition(parked.id, parked.version, [SessionState.SUSPENDED], SessionState.RESUMING)
    after = repo.get(parked.id)
    assert (after.state, after.version) == (SessionState.SUSPENDED, parked.version)


@pytest.mark.parametrize("delta", [-1, 0, 1])
@pytest.mark.parametrize("scope", ["member", "project"])
def test_gate_and_the_enforcement_rule_agree_at_the_limit(db, scope, delta):
    if scope == "member":
        _use(db, "u1", LIMITS.member_compute_seconds + delta)
    else:
        # Spread over members so that no single one reaches the member limit before the project does.
        share = LIMITS.project_compute_seconds / 10
        for user in range(9):
            _use(db, f"m{user}", share)
        _use(db, "m9", share + delta)
    running = _seed(db, state=SessionState.WORK)
    exhausted = delta >= 0
    try:
        gate(db, _candidate(), NOW)
        gated = False
    except (MemberQuota, ProjectQuota):
        gated = True
    refusal = quota_refusal(db, "p", "u1", NOW)
    assert gated == exhausted
    assert (refusal is not None) == exhausted
    assert (running.id in exhausted_session_ids(db, NOW)) == exhausted


def test_no_project_skips_the_gate(db):
    _fill(db, LIMITS.member_concurrency)
    gate(db, _candidate(project=None), NOW)


def test_member_quota_refuses_that_member_only(db):
    _use(db, "u1", LIMITS.member_compute_seconds)
    with pytest.raises(MemberQuota) as exc:
        gate(db, _candidate(user="u1"), NOW)
    assert exc.value.reason == "member_monthly_quota"
    gate(db, _candidate(user="u2"), NOW)


def test_project_quota_is_the_sum_of_its_members(db):
    share = LIMITS.project_compute_seconds / 4
    for user in ("u1", "u2", "u3", "u4"):
        _use(db, user, share)
    with pytest.raises(ProjectQuota) as exc:
        gate(db, _candidate(user="u5"), NOW)
    assert exc.value.reason == "project_monthly_quota"


def test_usage_below_the_cap_admits(db):
    _use(db, "u1", LIMITS.member_compute_seconds - 1)
    gate(db, _candidate(), NOW)


def test_last_month_and_other_project_usage_do_not_count(db):
    _use(db, "u1", LIMITS.member_compute_seconds, month=datetime(2026, 11, 1, tzinfo=UTC))
    _use(db, "u1", LIMITS.member_compute_seconds, project="other")
    gate(db, _candidate(), NOW)


def test_concurrency_is_refused_before_quota(db):
    _fill(db, LIMITS.member_concurrency)
    _use(db, "u1", LIMITS.project_compute_seconds)
    with pytest.raises(MemberConcurrency):
        gate(db, _candidate(), NOW)


def test_project_concurrency_is_named_before_member_concurrency(db):
    _fill(db, LIMITS.project_concurrency, users=("u1",))
    with pytest.raises(ProjectConcurrency):
        gate(db, _candidate(), NOW)


def test_lock_key_is_stable_and_per_project():
    assert project_lock_key("alpha") == project_lock_key("alpha")
    assert project_lock_key("alpha") != project_lock_key("beta")
    assert -(2**31) <= project_lock_key("alpha") < 2**31
    assert project_lock_key("alpha") == project_lock_key("alpha")  # same name, same key, in any process
    assert project_lock_key("alpha") == 238326196  # blake2b(4), a value a salted hash() could never repeat


# --- the seam in the repository ---------------------------------------------------------------------------------


class _Refuse(Exception):
    pass


def _refusing(db, session, now):
    raise _Refuse


def _repo(engine, admit=None):
    return CodeMinionsSessionRepository(engine=engine, admit=admit)


def test_transition_into_resuming_runs_the_gate_with_the_session(engine, db):
    parked = _seed(db, state=SessionState.SUSPENDED, binding="ended")
    db.close()
    seen = []
    repo = _repo(engine, lambda db_, session, now: seen.append((db_, session.id, session.project, session.user_id)))
    assert repo.transition(parked.id, parked.version, [SessionState.SUSPENDED], SessionState.RESUMING)
    assert [item[1:] for item in seen] == [(parked.id, "p", "u1")]
    assert isinstance(seen[0][0], Session)


def test_refused_transition_leaves_state_and_version(engine, db):
    parked = _seed(db, state=SessionState.SUSPENDED, binding="ended")
    db.close()
    repo = _repo(engine, _refusing)
    with pytest.raises(_Refuse):
        repo.transition(parked.id, parked.version, [SessionState.SUSPENDED], SessionState.RESUMING)
    after = repo.get(parked.id)
    assert (after.state, after.version, after.resuming_since) == (SessionState.SUSPENDED, parked.version, None)


@pytest.mark.parametrize(
    ("src", "dst"),
    [
        (SessionState.WORK, SessionState.SUSPENDING),
        (SessionState.RESUMING, SessionState.WORK),
        (SessionState.SUSPENDED, SessionState.STOPPING),
    ],
)
def test_other_edges_skip_the_gate(engine, db, src, dst):
    row = _seed(db, state=src, binding="open")
    db.close()
    repo = _repo(engine, _refusing)
    assert repo.transition(row.id, row.version, [src], dst)


def test_a_session_already_holding_a_slot_skips_the_gate_on_resuming(engine, db):
    row = _seed(db, state=SessionState.WORK, binding="open")
    db.close()
    repo = _repo(engine, _refusing)
    assert repo.transition(row.id, row.version, [SessionState.WORK], SessionState.RESUMING)


def test_a_lost_version_race_does_not_run_the_gate(engine, db):
    parked = _seed(db, state=SessionState.SUSPENDED, binding="ended")
    db.close()
    repo = _repo(engine, _refusing)
    assert not repo.transition(parked.id, parked.version + 1, [SessionState.SUSPENDED], SessionState.RESUMING)


def test_insert_runs_the_gate_before_the_row_exists_and_a_refusal_leaves_nothing(engine, db):
    def refuse_new(db_, session, now):
        assert db_.exec(select(CodeMinionsSession)).all() == []
        assert (session.project, session.user_id) == ("p", "u1")
        raise _Refuse

    with pytest.raises(_Refuse):
        _repo(engine, refuse_new).insert_session(user_id="u1", task="t", configuration={}, project="p")
    db.expire_all()
    assert db.exec(select(CodeMinionsSession)).all() == []


def test_bare_repository_insert_under_the_cap_is_admitted(engine):
    row = CodeMinionsSessionRepository(engine).insert_session(user_id="u1", task="t", configuration={}, project="p")
    assert row.state == SessionState.STARTING


def test_bare_repository_refuses_an_insert_over_the_cap(engine, db, ceiling):
    _at_ceiling(db, ceiling)
    db.close()
    with pytest.raises(TooManySessions):
        CodeMinionsSessionRepository(engine).insert_session(user_id="u1", task="t", configuration={}, project="pc")


def test_bare_repository_refuses_resuming_over_the_cap(engine, db, ceiling):
    _at_ceiling(db, ceiling)
    parked = _seed(db, state=SessionState.STOPPED, binding="ended")
    db.close()
    repo = CodeMinionsSessionRepository(engine)
    with pytest.raises(TooManySessions):
        repo.transition(parked.id, parked.version, [SessionState.STOPPED], SessionState.RESUMING)
    assert repo.get(parked.id).state == SessionState.STOPPED


def test_real_gate_refuses_a_full_member_on_continue_and_keeps_the_row(engine, db):
    _fill(db, LIMITS.member_concurrency)
    parked = _seed(db, state=SessionState.STOPPED, binding="ended")
    db.close()
    repo = _repo(engine, gate)
    with pytest.raises(MemberConcurrency):
        repo.transition(parked.id, parked.version, [SessionState.STOPPED], SessionState.RESUMING)
    after = repo.get(parked.id)
    assert (after.state, after.version) == (SessionState.STOPPED, parked.version)


# --- the per-user ceiling ---------------------------------------------------------------------------------------


@pytest.fixture
def ceiling(monkeypatch):
    """The ceiling at its real value: the file-wide roomy ceiling is undone for these tests."""
    monkeypatch.setattr(config, "CODEMINIONS_USER_LIVE_MAX", USER_MAX)
    return USER_MAX


def _at_ceiling(db, count):
    """``count`` held sessions of u1 spread over two projects, each well under the project and member limits."""
    for i in range(count):
        _seed(db, project=("pa", "pb")[i % 2])


def test_ceiling_spans_projects(db, ceiling):
    _at_ceiling(db, ceiling)
    with pytest.raises(TooManySessions) as exc:
        gate(db, _candidate(project="pc"), NOW)
    assert str(ceiling) in str(exc.value)
    gate(db, _candidate(project="pc", user="u2"), NOW)


def test_below_the_ceiling_admits(db, ceiling):
    _at_ceiling(db, ceiling - 1)
    gate(db, _candidate(project="pc"), NOW)


def test_project_less_session_is_refused_by_the_ceiling(db, ceiling):
    _at_ceiling(db, ceiling)
    with pytest.raises(TooManySessions):
        gate(db, _candidate(project=None), NOW)


def test_project_less_session_is_not_subject_to_project_limits(db, ceiling):
    users = tuple(f"u{i}" for i in range(LIMITS.project_concurrency))
    _fill(db, LIMITS.project_concurrency, users=users)
    _use(db, "u0", LIMITS.project_compute_seconds)
    gate(db, _candidate(project=None, user="fresh"), NOW)


def test_parked_sessions_do_not_count_toward_the_ceiling(db, ceiling):
    for _ in range(ceiling):
        _seed(db, state=SessionState.SUSPENDED, binding="ended")
    gate(db, _candidate(project="pc"), NOW)


def test_stopped_session_with_an_open_binding_counts_toward_the_ceiling(db, ceiling):
    for _ in range(ceiling):
        _seed(db, state=SessionState.STOPPED, binding="open")
    with pytest.raises(TooManySessions):
        gate(db, _candidate(project="pc"), NOW)


def test_stopped_session_with_an_open_binding_is_admitted_at_the_max(db, ceiling):
    own = _seed(db, project="pa", state=SessionState.STOPPED, binding="open")
    for _ in range(ceiling - 1):
        _seed(db, project="pb")
    gate(db, own, NOW)


def test_ceiling_is_checked_before_the_project_limits(db, ceiling):
    _at_ceiling(db, ceiling)
    _use(db, "u1", LIMITS.project_compute_seconds, project="pc")
    with pytest.raises(TooManySessions):
        gate(db, _candidate(project="pc"), NOW)


def test_concurrency_weight_changes_the_user_count(db, ceiling):
    _at_ceiling(db, 1)
    gate(db, _candidate(project="pc"), NOW)
    with _weighted(ceiling):
        with pytest.raises(TooManySessions):
            gate(db, _candidate(project="pc"), NOW)


def test_concurrency_weight_changes_the_member_count(db, roomy_ceiling):
    _fill(db, 1)
    gate(db, _candidate(), NOW)
    with _weighted(LIMITS.member_concurrency):
        with pytest.raises(MemberConcurrency):
            gate(db, _candidate(), NOW)


def test_concurrency_weight_changes_the_project_count(db, roomy_ceiling):
    users = tuple(f"u{i}" for i in range(LIMITS.project_concurrency // 2))
    _fill(db, len(users), users=users)
    gate(db, _candidate(user="fresh"), NOW)
    with _weighted(2):
        with pytest.raises(ProjectConcurrency):
            gate(db, _candidate(user="fresh"), NOW)


# --- the ceiling on every activation path -----------------------------------------------------------------------


def test_wake_at_the_ceiling_is_refused_across_projects(engine, db, ceiling):
    _at_ceiling(db, ceiling)
    parked = _seed(db, project="pc", state=SessionState.SUSPENDED, binding="ended")
    db.close()
    repo = _repo(engine, gate)
    with pytest.raises(TooManySessions):
        repo.transition(parked.id, parked.version, [SessionState.SUSPENDED], SessionState.RESUMING)
    assert repo.get(parked.id).state == SessionState.SUSPENDED


def test_continue_at_the_ceiling_is_refused_across_projects(engine, db, ceiling):
    _at_ceiling(db, ceiling)
    parked = _seed(db, project="pc", state=SessionState.STOPPED, binding="ended")
    db.close()
    repo = _repo(engine, gate)
    with pytest.raises(TooManySessions):
        repo.transition(parked.id, parked.version, [SessionState.STOPPED], SessionState.RESUMING)


def test_restore_from_failed_at_the_ceiling_is_refused(engine, db, ceiling):
    _at_ceiling(db, ceiling)
    failed = _seed(db, project="pc", state=SessionState.FAILED, binding="ended")
    db.close()
    with pytest.raises(TooManySessions):
        _repo(engine, gate).transition(failed.id, failed.version, [SessionState.FAILED], SessionState.RESUMING)


def test_start_at_the_ceiling_is_refused_and_leaves_no_row(engine, db, ceiling):
    _at_ceiling(db, ceiling)
    repo = _repo(engine, gate)
    with pytest.raises(TooManySessions):
        repo.insert_session(user_id="u1", task="t", configuration={}, project="pc")
    db.expire_all()
    assert len(db.exec(select(CodeMinionsSession)).all()) == ceiling


def test_recovery_and_restore_from_work_at_the_ceiling_are_not_gated(engine, db, ceiling):
    _at_ceiling(db, ceiling - 1)
    held = _seed(db, project="pc", state=SessionState.WORK, binding="open")
    db.close()
    assert _repo(engine, gate).transition(held.id, held.version, [SessionState.WORK], SessionState.RESUMING)


def test_transition_hands_the_stored_size_to_the_gate(engine, db):
    parked = _seed(db, state=SessionState.SUSPENDED, binding="ended")
    db.close()
    seen = []
    repo = _repo(engine, lambda db_, session, now: seen.append(session.size))
    assert repo.transition(parked.id, parked.version, [SessionState.SUSPENDED], SessionState.RESUMING)
    assert seen == ["standard"]


@pytest.mark.parametrize("state", sorted(SLOT_HOLDING_STATES - {SessionState.RESUMING}))
def test_recovery_of_a_slot_holding_session_never_reaches_the_gate(db, state):
    """AC4: work recovery (a session already in a slot-holding state) skips the quota gate, even when exhausted."""
    row = _seed(db, state=state)
    _use(db, "u1", LIMITS.member_compute_seconds)
    seen = []
    CodeMinionsSessionRepository._run_admission(
        db, row.id, (state, SessionState.RESUMING), lambda *args: seen.append(args), NOW
    )
    assert seen == []


@pytest.mark.parametrize("state", [SessionState.SUSPENDED, SessionState.STOPPED, SessionState.FAILED])
def test_wake_of_a_session_holding_no_slot_reaches_the_gate(db, state):
    row = _seed(db, state=state)
    seen = []
    CodeMinionsSessionRepository._run_admission(
        db, row.id, (state, SessionState.RESUMING), lambda *args: seen.append(args), NOW
    )
    assert len(seen) == 1
