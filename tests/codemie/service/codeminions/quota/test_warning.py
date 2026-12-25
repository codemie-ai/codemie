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

"""The 80% compute warning against a real (sqlite) database: one per recipient, scope and month, on that user's
active session, and readable in the chat on reopen."""

from datetime import UTC, datetime, timedelta, timezone

from unittest.mock import patch

import pytest
from sqlmodel import Session, SQLModel, select

from codemie.repository.codeminions_event_repository import CodeMinionsEventRepository
from codemie.repository.codeminions_quota_repository import add_usage
from codemie.rest_api.models.codeminions import (
    CodeMinionsBinding,
    CodeMinionsBackgroundTask,
    CodeMinionsChannelPosition,
    CodeMinionsEventCounter,
    CodeMinionsOwnerLease,
    CodeMinionsSession,
    CodeMinionsSessionEvent,
    CodeMinionsSessionSnapshot,
    SessionPhase,
    SessionState,
)
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage, CodeMinionsQuotaNotice
from codemie.service.codeminions.quota.policy import SizeFactors, limits_for
from codemie.service.codeminions.quota.warning import warn_quota
from codemie.service.codeminions_chat.chat_projection import PageContext, project
from tests.codemie.sqlite_harness import constrained_sqlite_engine

TABLES = [
    CodeMinionsSession.__table__,
    CodeMinionsSessionSnapshot.__table__,
    CodeMinionsBinding.__table__,
    CodeMinionsSessionEvent.__table__,
    CodeMinionsEventCounter.__table__,
    CodeMinionsChannelPosition.__table__,
    CodeMinionsBackgroundTask.__table__,
    CodeMinionsOwnerLease.__table__,
    CodeMinionsComputeUsage.__table__,
    CodeMinionsQuotaNotice.__table__,
]
DEC = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
JAN = datetime(2027, 1, 3, 10, 0, tzinfo=UTC)
LIMITS = limits_for("a")
PROJECT_CAP = LIMITS.project_compute_seconds
MEMBER_CAP = LIMITS.member_compute_seconds
MONTH = datetime(2026, 12, 1, tzinfo=UTC)
NEXT_MONTH = datetime(2027, 1, 1, tzinfo=UTC)


@pytest.fixture
def engine():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=TABLES)
    yield engine
    engine.dispose()


@pytest.fixture
def events(engine):
    return CodeMinionsEventRepository(engine=engine)


def _session(engine, user, *, project="a", state=SessionState.WORK):
    with Session(engine) as db:
        row = CodeMinionsSession(
            size="standard",
            user_id=user,
            task="t",
            configuration={},
            project=project,
            state=state,
            phase=SessionPhase.WORK,
        )
        db.add(row)
        db.commit()
        return row.id


def _usage(engine, user, seconds, *, project="a", month=MONTH):
    with Session(engine) as db:
        add_usage(db, project, user, month, "standard", seconds)
        db.commit()


def _warnings(engine):
    with Session(engine) as db:
        rows = db.exec(select(CodeMinionsSessionEvent).where(CodeMinionsSessionEvent.kind == "quota.warning")).all()
        return [(r.session_id, r.payload) for r in rows]


def test_project_crossing_warns_each_member_with_an_active_session_once(engine, events):
    s1, s2 = _session(engine, "u1"), _session(engine, "u2")
    _session(engine, "u3", state=SessionState.STOPPED)
    _usage(engine, "u1", PROJECT_CAP * 0.5)
    _usage(engine, "u2", PROJECT_CAP * 0.35)

    warn_quota(DEC, events=events)

    got = _warnings(engine)
    assert sorted(sid for sid, _ in got) == sorted([s1, s2])
    assert {p["scope"] for _, p in got} == {"project"}
    assert {p["project"] for _, p in got} == {"a"}


def test_repeat_pass_adds_no_second_warning(engine, events):
    _session(engine, "u1")
    _usage(engine, "u1", PROJECT_CAP * 0.85)

    warn_quota(DEC, events=events)
    warn_quota(DEC, events=events)

    assert len(_warnings(engine)) == 1
    with Session(engine) as db:
        assert len(db.exec(select(CodeMinionsQuotaNotice)).all()) == 1


def test_below_threshold_and_at_cap_do_not_warn(engine, events):
    _session(engine, "u1")
    _session(engine, "u2", project="b")
    _usage(engine, "u1", PROJECT_CAP * 0.5)
    _usage(engine, "u2", PROJECT_CAP, project="b")

    warn_quota(DEC, events=events)

    assert _warnings(engine) == []


def test_next_month_warns_again(engine, events):
    _session(engine, "u1")
    _usage(engine, "u1", PROJECT_CAP * 0.9)
    _usage(engine, "u1", PROJECT_CAP * 0.9, month=NEXT_MONTH)

    warn_quota(DEC, events=events)
    warn_quota(JAN, events=events)

    assert len(_warnings(engine)) == 2


def test_member_scope_warns_only_that_member(engine, events):
    s1 = _session(engine, "u1")
    _session(engine, "u2")
    _usage(engine, "u1", MEMBER_CAP * 0.9)
    _usage(engine, "u2", MEMBER_CAP * 0.1)

    warn_quota(DEC, events=events)

    got = _warnings(engine)
    assert [(sid, p["scope"]) for sid, p in got] == [(s1, "member")]


def test_warning_reads_usage_with_the_size_coefficient(engine, events):
    s1 = _session(engine, "u1")
    _usage(engine, "u1", MEMBER_CAP * 0.45)

    warn_quota(DEC, events=events)
    assert _warnings(engine) == []

    with patch(
        "codemie.service.codeminions.quota.usage.size_factors",
        return_value=SizeFactors(compute_coefficient=2, concurrency_weight=1),
    ):
        warn_quota(DEC, events=events)

    assert [(sid, p["scope"]) for sid, p in _warnings(engine)] == [(s1, "member")]


def test_recipient_without_active_session_gets_no_event_and_no_notice(engine, events):
    _session(engine, "u1", state=SessionState.STOPPED)
    _usage(engine, "u1", MEMBER_CAP * 0.9)

    warn_quota(DEC, events=events)

    assert _warnings(engine) == []
    with Session(engine) as db:
        assert db.exec(select(CodeMinionsQuotaNotice)).all() == []


def test_warning_text_names_the_scope_on_reopen(engine, events):
    _session(engine, "u1", project="alpha")
    _usage(engine, "u1", PROJECT_CAP * 0.85, project="alpha")
    warn_quota(DEC, events=events)
    ((_, payload),) = [w for w in _warnings(engine) if w[1]["scope"] == "project"]
    event = CodeMinionsSessionEvent.model_construct(
        seq=3, time="2026-12-16T10:00:00Z", kind="quota.warning", source="platform", payload=payload
    )

    frames = project(event, PageContext())

    assert frames is not None and len(frames) == 1
    assert "project alpha" in frames[0].thought.message
    assert "85%" in frames[0].thought.message


def test_second_pass_opens_only_the_read_transaction(engine, events):
    _session(engine, "u1")
    _usage(engine, "u1", PROJECT_CAP * 0.85)
    warn_quota(DEC, events=events)
    entered = []
    original = events.unit_of_work

    def counting():
        entered.append(1)
        return original()

    with patch.object(events, "unit_of_work", counting):
        assert warn_quota(DEC, events=events) == 0

    assert len(entered) == 1


def test_a_naive_or_non_utc_now_warns_for_its_utc_month(engine, events):
    _session(engine, "u1")
    _usage(engine, "u1", PROJECT_CAP * 0.85)
    plus_two = timezone(timedelta(hours=2))
    late_dec_in_jan_zone = datetime(2027, 1, 1, 1, 0, tzinfo=plus_two)  # 2026-12-31 23:00 UTC

    assert warn_quota(late_dec_in_jan_zone, events=events) == 1
    with Session(engine) as db:
        assert [n.month for n in db.exec(select(CodeMinionsQuotaNotice)).all()] == ["2026-12"]
    assert warn_quota(datetime(2026, 12, 16, 10, 0), events=events) == 0  # naive: read as UTC, already warned


def test_a_project_with_an_unknown_size_row_does_not_stop_the_warning_of_another(engine, events):
    _session(engine, "u1", project="a")
    _session(engine, "u2", project="b")
    with Session(engine) as db:
        add_usage(db, "a", "u1", MONTH, "gone", 10.0)
        db.commit()
    _usage(engine, "u2", PROJECT_CAP * 0.85, project="b")

    assert warn_quota(DEC, events=events) == 1
    assert {p["project"] for _, p in _warnings(engine)} == {"b"}
