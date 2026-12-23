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

from __future__ import annotations

from datetime import UTC, datetime
from typing import NamedTuple
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from codemie.clients.postgres import transactional_session
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.settings import Settings
from codemie.rest_api.models.usage.assistant_user_mapping import AssistantUserMapping
from codemie.rest_api.security.user import User
from codemie_acs.repository.decision_log_event import DecisionLogEvent
from codemie_acs.repository.relation import TIME_PARAM
from codemie_acs.service import decision_log_events, facade
from codemie_acs.service.authorize import authorize
from codemie_acs.service.context import AcsChannel, AcsContext, make_context
from codemie_acs.service.decision import ObjectTarget, OwnedTarget, ProjectTarget, Target
from codemie_acs.service.decision_log_pipeline import pipeline
from codemie_acs.service.errors import AcsError
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.rule_revision import RULE_REVISION
from codemie_acs.service.system_context import system_context
from codemie_acs.testing import acs_seam
from codemie_acs.vocabulary import Grade, ObjectType, PrincipalKind
from tests.codemie_acs.acs_rows import (
    ASSISTANT_ID,
    add_grant,
    add_lifetime,
    add_member,
    add_object,
    add_project_name,
    add_subject,
    assign_permissions,
    save_assistant,
)
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.conftest import seed_shipped_registry
from tests.codemie_acs.decision_time import pin_decision_time
from tests.codemie_acs.owned_classes import (
    GOVERNED_HOST_OPERATION,
    HOST_LESS_OPERATION,
    GovernedHostRecord,
    HostLessRecord,
    declare_owned_classes,
    save_governed_host_record,
    save_host_less_record,
)
from tests.codemie_acs.system_labels import LISTED_CONTEXT_OPERATION, TEST_LABEL, declare_test_label

SITE = "/v1/decision-log-events"
OWNER = "event-owner"
HOLDER = "event-holder"
ASSISTANT_OWNER = "event-assistant-owner"
MISSING_ID = "no-such-id"
PROJECT = "alpha"
PLATFORM_OPERATION = "data-source.import"
PLATFORM_PERMISSION = "data-source:import"
PROJECT_OPERATION = "assistant.create"
CHECK_FAILED_MESSAGE = "Access check failed"
ASSISTANT_LIST_FILTERS = {"type": "assistant", "operation": "assistant.list", "list_kind": "type_list"}


class World(NamedTuple):
    engine: Engine
    project_key: int
    integration_id: str


@pytest.fixture
def world(sync_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> World:
    seed_shipped_registry()
    set_mode(sync_engine, AcsMode.ENFORCE)
    declare_owned_classes(monkeypatch)
    for subject_id in (OWNER, HOLDER, ASSISTANT_OWNER):
        add_subject(sync_engine, subject_id)
    project_key = add_lifetime(sync_engine, ())
    add_project_name(sync_engine, project_key, PROJECT)
    add_member(sync_engine, project_key, HOLDER)
    save_assistant(PROJECT)
    add_object(sync_engine, ObjectType.ASSISTANT, ASSISTANT_ID, ASSISTANT_OWNER, project_key)
    add_grant(sync_engine, ASSISTANT_ID, PrincipalKind.USER, HOLDER, Grade.VIEW, ObjectType.ASSISTANT)
    assign_permissions(sync_engine, HOLDER, ["assistant:read"], project_key)
    assign_permissions(sync_engine, HOLDER, [PLATFORM_PERMISSION, "conversation:admin-list"])
    assign_permissions(sync_engine, OWNER, ["personal-integration:delete"])
    return World(sync_engine, project_key, save_host_less_record(OWNER))


def _context(subject_id: str = HOLDER) -> AcsContext:
    return make_context(User(id=subject_id, username=subject_id, name=subject_id), "corr-1")


def _events() -> list[DecisionLogEvent]:
    return pipeline.queue.take(1000)


def _only_event() -> DecisionLogEvent:
    [event] = _events()
    return event


def _check(context: AcsContext, object_id: str = ASSISTANT_ID):
    return facade.check(context, "assistant.read", Target(ObjectType.ASSISTANT, object_id), SITE, model=Assistant)


def _visible(context: AcsContext):
    return facade.visible(context, "assistant.list", SITE, model=Assistant)


def _list_text(context: AcsContext):
    return facade.list_text(context, "assistant.list", SITE, model=Assistant)


def _project_key_text(world: World) -> str:
    return str(world.project_key)


def test_a_decision_and_a_list_put_one_event_each_in_activating_and_none_in_legacy(world):
    for mode, events in ((AcsMode.LEGACY, 0), (AcsMode.ACTIVATING, 1)):
        set_mode(world.engine, mode)

        _check(_context())
        decisions = _events()
        _visible(_context())
        lists = _events()

        assert [event.event_type for event in decisions] == ["decision.made"] * events, mode
        assert [event.event_type for event in lists] == ["list.filtered"] * events, mode


def test_an_object_decision_puts_one_event_with_the_envelope_and_the_native_values(world, monkeypatch):
    pinned = pin_decision_time(monkeypatch)
    subject, caller = (User(id=user_id, username=user_id, name=user_id) for user_id in (HOLDER, OWNER))
    context = make_context(subject, "corr-1", caller=caller, channel=AcsChannel.TEAMS)

    decision = _check(context)
    event = _only_event()

    assert decision.allowed is True
    assert event.table == "decision"
    assert event.event_type == "decision.made"
    assert str(UUID(event.event_id).version) == "4"
    assert event.occurred_at == pinned
    assert event.caller_id == OWNER
    assert event.subject_id == HOLDER
    assert event.subject_type == "user"
    assert event.channel == "teams"
    assert event.correlation_id == "corr-1"
    assert event.object_type == "assistant"
    assert event.operation == "assistant.read"
    assert event.permission == "assistant:read"
    assert event.object_id == ASSISTANT_ID
    assert event.project_key == _project_key_text(world)
    assert event.mode == "enforce"
    assert event.epoch == context.time.value.epoch
    assert event.rule_revision == RULE_REVISION
    assert event.native_verdict == "allow"
    assert event.snapshot
    assert event.xact_id is None
    assert event.legacy_verdict is None
    assert event.difference_class is None
    assert event.credential_source is None
    assert event.cause is None
    assert event.list_filters is None


def test_a_refused_and_a_missing_object_put_one_deny_event_each(world):
    denied = authorize(_context(OWNER), "assistant.read", ObjectTarget(Assistant, ASSISTANT_ID), refuse=False)
    denied_event = _only_event()
    missing = authorize(_context(), "assistant.read", ObjectTarget(Assistant, MISSING_ID), refuse=False)
    missing_event = _only_event()

    assert (denied.found, denied.allowed) == (True, False)
    assert (denied_event.native_verdict, denied_event.object_id) == ("deny", ASSISTANT_ID)
    assert missing.found is False
    assert (missing_event.native_verdict, missing_event.object_id) == ("deny", MISSING_ID)
    assert (missing_event.project_key, missing_event.xact_id, missing_event.snapshot) == (None, None, None)


def test_a_gate_and_a_project_decision_put_one_event_each_with_no_object(world, monkeypatch):
    pinned = pin_decision_time(monkeypatch)

    gate = facade.gate_decision(_context(), PLATFORM_PERMISSION, SITE)
    gate_event = _only_event()
    project = authorize(_context(), PROJECT_OPERATION, ProjectTarget(PROJECT), refuse=False)
    project_event = _only_event()

    assert gate.allowed is True
    assert gate_event.event_type == "decision.made"
    assert (gate_event.operation, gate_event.permission) == (PLATFORM_OPERATION, PLATFORM_PERMISSION)
    assert (gate_event.object_type, gate_event.object_id, gate_event.project_key) == (None, None, None)
    assert gate_event.native_verdict == "allow"
    assert gate_event.snapshot
    assert gate_event.occurred_at == pinned
    assert project.allowed is False
    assert (project_event.operation, project_event.object_id) == (PROJECT_OPERATION, None)
    assert project_event.project_key == _project_key_text(world)
    assert project_event.native_verdict == "deny"


def test_an_event_of_a_system_context_has_the_label_the_system_type_and_the_system_channel(world, monkeypatch):
    declare_test_label(monkeypatch)

    with system_context(TEST_LABEL) as context:
        authorize(context, LISTED_CONTEXT_OPERATION.name, None, refuse=False)

    event = _only_event()
    assert (event.caller_id, event.subject_id, event.subject_type) == (TEST_LABEL, TEST_LABEL, "system")
    assert (event.channel, event.correlation_id) == ("system", context.correlation_id)


def test_an_allowed_and_a_missing_owned_record_put_one_event_each_with_the_record_id(world, monkeypatch):
    pinned = pin_decision_time(monkeypatch)

    allowed = authorize(
        _context(OWNER), HOST_LESS_OPERATION, OwnedTarget(HostLessRecord, world.integration_id), refuse=False
    )
    event = _only_event()
    missing = authorize(_context(OWNER), HOST_LESS_OPERATION, OwnedTarget(HostLessRecord, MISSING_ID), refuse=False)
    missing_event = _only_event()

    assert allowed.allowed is True
    assert event.event_type == "decision.made"
    assert event.operation == HOST_LESS_OPERATION
    assert event.object_id == world.integration_id
    assert event.native_verdict == "allow"
    assert event.snapshot
    assert event.xact_id is None
    assert event.occurred_at == pinned
    assert missing.found is False
    assert (missing_event.native_verdict, missing_event.object_id) == ("deny", MISSING_ID)


def test_an_owned_record_event_takes_the_type_and_the_permission_from_the_governed_host(world):
    record_id = save_governed_host_record(HOLDER, ASSISTANT_ID)

    authorize(_context(), GOVERNED_HOST_OPERATION, OwnedTarget(GovernedHostRecord, record_id), refuse=False)
    facade.list_text(_context(), GOVERNED_HOST_OPERATION, SITE, model=AssistantUserMapping)

    decision, listed = _events()
    assert (decision.event_type, listed.event_type) == ("decision.made", "list.filtered")
    for event in (decision, listed):
        assert (event.object_type, event.permission) == ("assistant", "mapping:manage")
    assert decision.project_key == _project_key_text(world)


def test_decisions_in_a_transaction_that_wrote_have_its_transaction_id_and_snapshot(world):
    decisions = {
        "assistant.read": lambda: _check(_context()),
        PLATFORM_OPERATION: lambda: facade.gate_decision(_context(), PLATFORM_PERMISSION, SITE),
        PROJECT_OPERATION: lambda: authorize(_context(), PROJECT_OPERATION, ProjectTarget(PROJECT), refuse=False),
        HOST_LESS_OPERATION: lambda: authorize(
            _context(OWNER), HOST_LESS_OPERATION, OwnedTarget(HostLessRecord, world.integration_id), refuse=False
        ),
    }
    with transactional_session() as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        session.execute(
            text(
                "INSERT INTO acs_writer_session (started_at, rule_revision, last_seen_at, last_flush_at) "
                "VALUES (now(), 'revision-under-test', now(), now())"
            )
        )
        for decide in decisions.values():
            decide()
        xact_id, snapshot = session.execute(
            text("SELECT pg_current_xact_id()::text, pg_current_snapshot()::text")
        ).one()

    assert [(event.operation, event.xact_id, event.snapshot) for event in _events()] == [
        (operation, xact_id, snapshot) for operation in decisions
    ]


def test_each_list_form_puts_one_event_with_the_time_of_the_list_parameters_and_the_filters(world):
    for form, call in (("visible", _visible), ("list_text", _list_text)):
        result = call(_context())

        event = _only_event()
        assert event.table == "decision", form
        assert event.event_type == "list.filtered", form
        assert event.occurred_at == result.params[TIME_PARAM], form
        assert event.native_verdict == "allow", form
        assert event.operation == "assistant.list", form
        assert event.object_type == "assistant", form
        assert event.permission == "assistant:read", form
        assert (event.object_id, event.project_key, event.xact_id, event.snapshot) == (None, None, None, None), form
        assert (event.legacy_verdict, event.difference_class, event.credential_source, event.cause) == (None,) * 4, form
        assert event.caller_id == HOLDER, form
        assert event.correlation_id == "corr-1", form
        assert event.mode == "enforce", form
        assert event.rule_revision == RULE_REVISION, form
        assert event.list_filters == ASSISTANT_LIST_FILTERS, form


def test_the_admin_list_and_an_owned_record_list_put_an_event_with_their_own_list_kind(world):
    facade.visible(_context(), "conversation.admin-list", SITE, model=Conversation)
    admin = _only_event()
    facade.list_text(_context(), HOST_LESS_OPERATION, SITE, model=Settings)
    owned = _only_event()

    assert (admin.event_type, admin.operation) == ("list.filtered", "conversation.admin-list")
    assert admin.permission == "conversation:admin-list"
    assert admin.list_filters == {
        "type": "conversation",
        "operation": "conversation.admin-list",
        "list_kind": "admin_list",
    }
    assert (owned.event_type, owned.operation) == ("list.filtered", HOST_LESS_OPERATION)
    assert owned.list_filters == {
        "owned_class": "settings",
        "operation": HOST_LESS_OPERATION,
        "list_kind": "owned_list",
    }


@acs_seam(mode=AcsMode.ENFORCE)
def test_under_the_seam_nothing_is_put():
    facade.gate_decision(_context(), PLATFORM_PERMISSION, SITE)
    _visible(_context())

    assert _events() == []


@pytest.mark.parametrize(
    "call",
    [
        lambda: facade.check(
            _context(), "skill.read", Target(ObjectType.ASSISTANT, ASSISTANT_ID), SITE, model=Assistant
        ),
        lambda: facade.visible(_context(), "assistant.read", SITE, model=Assistant),
    ],
    ids=["no check for the operation", "no list check"],
)
def test_a_failure_before_the_implementation_call_puts_nothing(world, call):
    with pytest.raises(AcsError):
        call()

    assert _events() == []


class _Raising:
    def __init__(self, failure: Exception) -> None:
        self.failure = failure

    def check_object(self, context, operation, target, model):
        raise self.failure

    def check_context(self, context, operation, project_name):
        raise self.failure

    def check_owned(self, context, operation, target, owned):
        raise self.failure

    def list_access(self, context, target, operation, model):
        raise self.failure

    def list_text(self, context, target, operation, model):
        raise self.failure


def test_a_failing_implementation_puts_an_error_event_with_the_time_taken_before_the_call(world, monkeypatch):
    calls = {
        "object": (lambda: _check(_context()), "decision.made", None),
        "gate": (lambda: facade.gate_decision(_context(), PLATFORM_PERMISSION, SITE), "decision.made", None),
        "owned": (
            lambda: authorize(_context(OWNER), HOST_LESS_OPERATION, OwnedTarget(HostLessRecord, "any"), refuse=False),
            "decision.made",
            None,
        ),
        "visible": (lambda: _visible(_context()), "list.filtered", ASSISTANT_LIST_FILTERS),
        "list_text": (lambda: _list_text(_context()), "list.filtered", ASSISTANT_LIST_FILTERS),
    }
    monkeypatch.setattr(facade, "_implementations", {AcsMode.ENFORCE: _Raising(RuntimeError("broke"))})

    for form, (call, event_type, list_filters) in calls.items():
        before = datetime.now(UTC)
        with pytest.raises(AcsError) as caught:
            call()

        event = _only_event()
        assert (caught.value.code, caught.value.message) == (500, CHECK_FAILED_MESSAGE), form
        assert (event.event_type, event.native_verdict) == (event_type, "error"), form
        assert before <= event.occurred_at <= datetime.now(UTC), form
        assert (event.mode, event.rule_revision) == ("enforce", RULE_REVISION), form
        assert (event.project_key, event.xact_id, event.snapshot) == (None, None, None), form
        assert event.list_filters == list_filters, form


def test_an_event_that_cannot_be_built_is_counted_as_a_drop_and_leaves_the_outcome_of_the_decision(
    world, monkeypatch, captured_logs
):
    before = datetime.now(UTC)

    def broken(*args, **kwargs):
        raise RuntimeError("builder broke")

    for builder in ("decision_event", "list_event", "error_event"):
        monkeypatch.setattr(decision_log_events, builder, broken)

    decision = _check(_context())
    _visible(_context())
    monkeypatch.setattr(facade, "_implementations", {AcsMode.ENFORCE: _Raising(RuntimeError("broke"))})
    with pytest.raises(AcsError) as caught:
        _check(_context())

    assert decision.allowed is True
    assert caught.value.message == CHECK_FAILED_MESSAGE
    assert isinstance(caught.value.__cause__, RuntimeError)
    assert str(caught.value.__cause__) == "broke"
    assert _events() == []
    drops = pipeline.queue.take_drops()
    assert drops is not None
    assert drops.count == 3
    assert before <= drops.starts_at <= drops.ends_at <= datetime.now(UTC)
    assert len([r for r in captured_logs if r.message.startswith("acs_decision_log_event_failed:")]) == 3
