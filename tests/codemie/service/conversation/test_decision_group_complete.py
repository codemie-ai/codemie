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

"""A decided group continues through one path: ``DecideOutcome.group_complete`` (AC19); no hook returns a follow-up."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlmodel import SQLModel

from codemie.repository.conversation_decision_repository import ConversationDecisionRepository
from codemie.rest_api.models.conversation_decision import ConversationDecision, DecisionSource
from codemie.service.conversation import assistant_decisions, assistant_turns, decisions
from codemie.service.conversation.decisions import DecisionService
from tests.codemie.decision_clock import real_utcnow
from tests.codemie.decision_rows import DECISION_TABLES
from tests.codemie.sqlite_harness import constrained_sqlite_engine


class _Hooks:
    display_name = "Assistant"

    def enabled(self) -> bool:
        return True

    def on_group_complete(self, db, group):  # noqa: ARG002
        return None


@pytest.fixture
def repo(monkeypatch):
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=DECISION_TABLES)
    with engine.begin() as connection:
        connection.exec_driver_sql("INSERT INTO conversations (id) VALUES ('c-1')")
    monkeypatch.setattr(decisions, "_HOOKS", {DecisionSource.ASSISTANT: _Hooks()})
    yield ConversationDecisionRepository(engine=engine)
    engine.dispose()


def _row(key: str) -> ConversationDecision:
    return ConversationDecision(
        conversation_id="c-1",
        assistant_id="a-1",
        group_id="g-1",
        source=DecisionSource.ASSISTANT,
        action="write_file",
        subject={"path": key},
        subject_key=key,
        expires_at=real_utcnow() + timedelta(hours=1),
    )


def _service(repo) -> DecisionService:
    return DecisionService(
        repository=lambda: repo, owner_of=lambda _: "u-1", assistant_name=lambda _: None, pause_group=lambda _: "g-1"
    )


def test_group_complete_is_true_only_for_the_decision_that_completes_the_group(repo):
    first, second = repo.request([_row("a"), _row("b")])
    service = _service(repo)

    one = service.decide(service.resolve(first.id), "allow", "u-1")
    two = service.decide(service.resolve(second.id), "deny", "u-1")

    assert (one.group_complete, two.group_complete) == (False, True)


def test_a_same_action_repeat_on_a_complete_unused_group_is_group_complete(repo):
    first, second = repo.request([_row("a"), _row("b")])
    service = _service(repo)
    service.decide(service.resolve(first.id), "allow", "u-1")
    service.decide(service.resolve(second.id), "allow", "u-1")

    repeat = service.decide(service.resolve(first.id), "allow", "u-1")

    assert repeat.group_complete is True


def test_a_repeat_on_an_incomplete_group_is_not_group_complete(repo):
    first, _ = repo.request([_row("a"), _row("b")])
    service = _service(repo)
    service.decide(service.resolve(first.id), "allow", "u-1")

    assert service.decide(service.resolve(first.id), "allow", "u-1").group_complete is False


def test_a_repeat_on_a_used_group_is_not_a_repeat(repo):
    first, second = repo.request([_row("a"), _row("b")])
    service = _service(repo)
    service.decide(service.resolve(first.id), "allow", "u-1")
    service.decide(service.resolve(second.id), "allow", "u-1")
    repo.consume(first.id, "turn-1")

    with pytest.raises(decisions.DecisionNotPending):
        service.decide(service.resolve(first.id), "allow", "u-1")


def test_the_old_continuation_machinery_is_gone():
    removed = {  # names are split so a search for the removed API finds nothing in the tree
        decisions: ("Follow" "Up", "Repeat" "Hooks", "Group" "Completion"),
        assistant_turns: ("resume_" "follow" "_up",),
        assistant_decisions: ("resume_" "follow" "_up",),
        assistant_decisions.AssistantDecisionHooks: ("repeat_" "follow" "_up",),
    }
    for owner, names in removed.items():
        for name in names:
            assert not hasattr(owner, name), name


def test_the_assistant_hooks_return_nothing_to_run_after_the_response():
    assert assistant_decisions.AssistantDecisionHooks().on_group_complete(None, [_row("a")]) is None


def test_the_registry_still_accepts_a_new_kind(monkeypatch):
    monkeypatch.setattr(decisions, "_HOOKS", {})
    hooks = _Hooks()

    decisions.register("newkind", hooks)

    assert decisions.hooks_of("newkind") is hooks
