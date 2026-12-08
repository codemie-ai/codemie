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

"""The conversation's decisions and the feed's lapse timer judge expiry at the database time they read, whatever the
pod clock says."""

from __future__ import annotations

from datetime import UTC, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import SQLModel

from codemie.core.tool_call_pending import ToolCallPendingEvent
from codemie.repository.conversation_decision_repository import ConversationDecisionRepository
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource, DecisionState
from codemie.service.conversation import decisions
from codemie.service.conversation.decisions import (
    DecisionService,
    OpenItems,
    PendingDecision,
    RequestedBy,
    item_state,
)
from codemie.service.conversation.feed_service import _next_lapse
from tests.codemie.decision_rows import DECISION_TABLES
from tests.codemie.decision_clock import SKEWS, real_utcnow, skew_pod_clock
from tests.codemie.sqlite_harness import constrained_sqlite_engine

CONVERSATION = SimpleNamespace(id="c-1", user_id="u-1")
OWNER = SimpleNamespace(id="u-1")


class _Hooks:
    display_name = "Assistant"

    def enabled(self) -> bool:
        return True

    def on_group_complete(self, db, group):  # noqa: ARG002
        return None


# The one assistant pause of ``c-1`` its items belong to.
PAUSE_GROUP = "pause-1"


@pytest.fixture
def repo(monkeypatch):
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=DECISION_TABLES)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO conversations (id) VALUES ('c-1')")
    monkeypatch.setattr(decisions, "_HOOKS", {DecisionSource.ASSISTANT: _Hooks()})
    yield ConversationDecisionRepository(engine=engine)
    engine.dispose()


def _pending(key: str, expires_in: timedelta) -> ConversationDecision:
    return ConversationDecision(
        conversation_id="c-1",
        group_id=PAUSE_GROUP,
        source=DecisionSource.ASSISTANT,
        action="write_file",
        subject={"path": key},
        subject_key=key,
        expires_at=real_utcnow() + expires_in,
    )


def _service(repo) -> DecisionService:
    return DecisionService(
        repository=lambda: repo,
        owner_of=lambda _: OWNER.id,
        assistant_name=lambda _: None,
        pause_group=lambda _: PAUSE_GROUP,
    )


@pytest.mark.parametrize("skew", SKEWS)
def test_items_are_judged_at_the_database_time(repo, monkeypatch, skew):
    ahead, past = repo.request([_pending("ahead", timedelta(hours=1)), _pending("past", timedelta(hours=-1))])
    service = _service(repo)
    skew_pod_clock(monkeypatch, skew)

    recorded = service.decide(service.resolve(ahead.id), "allow", "u-1")
    repeated = service.decide(service.resolve(ahead.id), "allow", "u-1")
    service.decide(service.resolve(past.id), "allow", "u-1")
    opened = service.open_items(CONVERSATION, OWNER)
    closed = service.closed_since(CONVERSATION, OWNER, {past.id}, db_now=opened.db_now)

    for item in (recorded.item, repeated.item):
        assert (item.state, item.expires_at is not None) == ("approved", True)
    assert [(item.item_id, item.state) for item in opened.items] == [(ahead.id, "approved")]
    assert opened.items[0].expires_at is not None
    assert abs((opened.db_now - real_utcnow()).total_seconds()) < 5
    assert [(item.item_id, item.state) for item in closed] == [(past.id, "expired")]


def test_an_approved_item_with_an_expiry_needs_a_time():
    row = _pending("t", timedelta(hours=1))
    row.state = DecisionState.APPROVED
    with pytest.raises(ValueError):
        item_state(row, None)


def _expiring(expires_at) -> PendingDecision:
    return PendingDecision(
        item_id="i-1",
        requested_by=RequestedBy(kind="assistant", id="a", name="A"),
        card=ToolCallPendingEvent(pending_tool_call_id="i-1", tool_name="t", tool_args={}),
        state="approved",
        updated_at="2026-12-01T00:00:00Z",
        expires_at=expires_at.replace(tzinfo=UTC).isoformat(),
    )


@pytest.mark.parametrize("skew", SKEWS)
def test_the_next_lapse_counts_from_the_database_time_on_the_monotonic_clock(monkeypatch, skew):
    skew_pod_clock(monkeypatch, skew)
    db_now = real_utcnow() + timedelta(days=3)  # far from both clocks: only the read's time counts
    ahead = OpenItems([_expiring(db_now + timedelta(seconds=5))], db_now=db_now, read_at=100.0)
    gone = OpenItems([_expiring(db_now - timedelta(seconds=5))], db_now=db_now, read_at=100.0)

    assert _next_lapse(ahead, clock=lambda: 101.0) == pytest.approx(4.05)
    assert _next_lapse(gone, clock=lambda: 101.0) == pytest.approx(0.05)
    assert _next_lapse(OpenItems(ahead.items, db_now=None, read_at=100.0), clock=lambda: 101.0) is None
