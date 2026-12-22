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

from collections.abc import Callable
from typing import Any, NamedTuple, NoReturn
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from codemie.clients.postgres import get_session, transactional_session
from codemie.core.models import Application
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.settings import CredentialTypes, Settings, SettingType
from codemie.rest_api.security.user import User
from codemie_acs.service import facade
from codemie_acs.service.authorize import authorize
from codemie_acs.service.codes import AcsDenialError
from codemie_acs.service.context import (
    AcsContext,
    get_request_context,
    make_anonymous_context,
    make_context,
    reset_request_context,
    set_request_context,
)
from codemie_acs.service.decision import (
    AuthorizeTarget,
    ObjectTarget,
    OwnedTarget,
    ProjectTarget,
    Target,
)
from codemie_acs.service.errors import AcsError, AcsNotFoundError
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.service.system_context import system_context
from codemie_acs.vocabulary import Grade, ObjectType, PrincipalKind
from tests.codemie_acs.acs_rows import (
    add_grant,
    add_lifetime,
    add_member,
    add_object,
    add_project_name,
    add_subject,
    assign_permissions,
)
from tests.codemie_acs.capture import Logged, mode_reads, set_mode, statements
from tests.codemie_acs.legacy_rows import save_conversation
from tests.codemie_acs.owned_classes import (
    GOVERNED_HOST_OPERATION,
    HOST_LESS_OPERATION,
    HOST_LESS_OPERATION_WITH_NO_ANY,
    OWNED_REGISTRY,
    PROJECT_HOST_OPERATION,
    GovernedHostRecord,
    HostLessRecord,
    ProjectHostRecord,
    declare_owned_classes,
    save_governed_host_record,
    save_host_less_record,
    save_project_host_record,
)
from tests.codemie_acs.system_labels import (
    LISTED_ASSISTANT_OPERATION,
    LISTED_CONTEXT_OPERATION,
    LISTED_OWNED_OPERATION,
    TEST_LABEL,
    declare_test_label,
)

OWNER = "owner"
HOLDER = "holder"
ASSISTANT_OWNER = "assistant-owner"
ASSISTANT_ID = "authorize-assistant"
MISSING_ID = "no-such-id"
PROJECT = "alpha"
OTHER_PROJECT = "beta"
GATE_SITE = "/v1/gate"
SERVERS = [{"name": "first", "enabled": True, "use_custom_config": False, "mcp_config_id": None, "command": "npx"}]

ASSISTANT_READ = "assistant.read"
ASSISTANT_UPDATE = "assistant.update"
PROJECT_OPERATION = "assistant.create"
NO_MEMBER_RULE_OPERATION = "user.read"
PLATFORM_OPERATION = "data-source.import"
PLATFORM_PERMISSION = "data-source:import"
CONVERSATION_ADMIN_OPERATION = "conversation.admin-read"
LLM_KEY_OPERATION = "integration.manage-llm-key"

ALLOWED = "allowed"
NOT_FOUND = "not found"
DENIED = "denied"
STANDARD_NOT_FOUND = (404, "Not found", None, None)


class World(NamedTuple):
    engine: Engine
    project_key: int
    other_project_key: int
    mapping_id: str
    guardrail_id: str
    other_guardrail_id: str
    integration_id: str


def _save_assistant() -> None:
    with get_session() as session:
        session.add(Application(id=PROJECT, name=PROJECT, display_name=PROJECT))
        session.add(
            Assistant(
                id=ASSISTANT_ID,
                name="authorize",
                description="d",
                system_prompt="p",
                project=PROJECT,
                mcp_servers=SERVERS,
            )
        )
        session.commit()


@pytest.fixture
def owned(monkeypatch) -> None:
    declare_owned_classes(monkeypatch)


@pytest.fixture
def world(sync_engine, monkeypatch) -> World:
    sync(SHIPPED_REGISTRY)
    set_mode(sync_engine, AcsMode.ENFORCE)
    declare_owned_classes(monkeypatch)
    for subject_id in (OWNER, HOLDER, ASSISTANT_OWNER):
        add_subject(sync_engine, subject_id)
    project_key = add_lifetime(sync_engine, ())
    other_project_key = add_lifetime(sync_engine, ())
    add_project_name(sync_engine, project_key, PROJECT)
    add_project_name(sync_engine, other_project_key, OTHER_PROJECT)
    _save_assistant()
    add_object(sync_engine, ObjectType.ASSISTANT, ASSISTANT_ID, ASSISTANT_OWNER, project_key)
    return World(
        sync_engine,
        project_key,
        other_project_key,
        save_governed_host_record(OWNER, ASSISTANT_ID),
        save_project_host_record(OWNER, PROJECT),
        save_project_host_record(OWNER, OTHER_PROJECT),
        save_host_less_record(OWNER),
    )


def _user(subject_id: str) -> User:
    return User(id=subject_id, username=subject_id, name=subject_id)


def _context(subject_id: str = HOLDER):
    return make_context(_user(subject_id), "corr")


def _holds(world: World, subject_id: str, *codes: str, project: bool = False, other: bool = False) -> None:
    project_key = world.other_project_key if other else world.project_key if project else None
    assign_permissions(world.engine, subject_id, codes, project_key)


def _grant(world: World, grade: Grade) -> None:
    add_grant(world.engine, ASSISTANT_ID, PrincipalKind.USER, HOLDER, grade, ObjectType.ASSISTANT)


def _member(world: World, subject_id: str = HOLDER) -> None:
    add_member(world.engine, world.project_key, subject_id)


def _assistant(world: World) -> AuthorizeTarget:
    return ObjectTarget(Assistant, ASSISTANT_ID)


def _alpha(world: World) -> AuthorizeTarget:
    return ProjectTarget(PROJECT)


def _no_target(world: World) -> AuthorizeTarget:
    return None


def _mapping(world: World) -> AuthorizeTarget:
    return OwnedTarget(GovernedHostRecord, world.mapping_id)


def _guardrail(world: World) -> AuthorizeTarget:
    return OwnedTarget(ProjectHostRecord, world.guardrail_id)


def _integration(world: World) -> AuthorizeTarget:
    return OwnedTarget(HostLessRecord, world.integration_id)


def _outcome(call: Callable[[], Any]) -> str:
    try:
        decision = call()
    except AcsNotFoundError:
        return NOT_FOUND
    except AcsDenialError as denial:
        assert (denial.code, denial.details) == (403, {"acs_code": "access_denied"})
        return DENIED
    assert decision.allowed is True
    return ALLOWED


def _check_failures(records: list[Logged]) -> list[Logged]:
    return [record for record in records if record.message.startswith("acs_check_failed:")]


def _authorize_site(operation: str) -> str:
    return f"authorize {operation} at {__name__}:"


def _assert_one_check_failure(caught: pytest.ExceptionInfo, captured_logs: list[Logged], site: str) -> None:
    assert (caught.value.code, caught.value.message) == (500, "Access check failed")
    failures = _check_failures(captured_logs)
    assert len(failures) == 1
    assert f"site={site}" in failures[0].message


class OutcomeCase(NamedTuple):
    name: str
    subject_id: str
    setup: Callable[[World], None]
    operation: str
    target: Callable[[World], AuthorizeTarget]
    expected: str


def _view_grant_and_read(world: World) -> None:
    _grant(world, Grade.VIEW)
    _holds(world, HOLDER, "assistant:read", project=True)


def _view_grant_and_update(world: World) -> None:
    _grant(world, Grade.VIEW)
    _holds(world, HOLDER, "assistant:update", project=True)


def _member_with_create(world: World) -> None:
    _member(world)
    _holds(world, HOLDER, "assistant:create", project=True)


def _non_member_with_create(world: World) -> None:
    _holds(world, HOLDER, "assistant:create", project=True)


def _platform_import(world: World) -> None:
    _holds(world, HOLDER, PLATFORM_PERMISSION)


def _project_scoped_import(world: World) -> None:
    _member(world)
    _holds(world, HOLDER, PLATFORM_PERMISSION, project=True)


def _owner_mapping_manage(world: World) -> None:
    _holds(world, OWNER, "mapping:manage", project=True)


def _owner_integration_delete(world: World) -> None:
    _holds(world, OWNER, "personal-integration:delete")


def _host_verb_holder(world: World) -> None:
    _grant(world, Grade.USE)
    _holds(world, HOLDER, "mapping:manage", project=True)


def _guardrail_any_in_project(world: World) -> None:
    _holds(world, HOLDER, "guardrail:manage", "guardrail:manage-any", project=True)


def _guardrail_any_in_other_project(world: World) -> None:
    _holds(world, HOLDER, "guardrail:manage", project=True)
    _holds(world, HOLDER, "guardrail:manage-any", other=True)


def _guardrail_any_without_manage(world: World) -> None:
    _holds(world, HOLDER, "guardrail:manage-any", project=True)


def _integration_delete_any(world: World) -> None:
    _holds(world, HOLDER, "personal-integration:delete", "personal-integration:delete-any")


OUTCOME_CASES = [
    OutcomeCase("obj grant", HOLDER, _view_grant_and_read, ASSISTANT_READ, _assistant, ALLOWED),
    OutcomeCase("obj lower verb", HOLDER, _view_grant_and_update, ASSISTANT_UPDATE, _assistant, DENIED),
    OutcomeCase("prj member", HOLDER, _member_with_create, PROJECT_OPERATION, _alpha, ALLOWED),
    OutcomeCase("prj non-member", HOLDER, _non_member_with_create, PROJECT_OPERATION, _alpha, DENIED),
    OutcomeCase("plt platform", HOLDER, _platform_import, PLATFORM_OPERATION, _no_target, ALLOWED),
    OutcomeCase("plt project-scoped", HOLDER, _project_scoped_import, PLATFORM_OPERATION, _no_target, DENIED),
    OutcomeCase("own governed host owner", OWNER, _owner_mapping_manage, GOVERNED_HOST_OPERATION, _mapping, ALLOWED),
    OutcomeCase("own host verb holder", HOLDER, _host_verb_holder, GOVERNED_HOST_OPERATION, _mapping, ALLOWED),
    OutcomeCase(
        "own any in the record project",
        HOLDER,
        _guardrail_any_in_project,
        PROJECT_HOST_OPERATION,
        _guardrail,
        ALLOWED,
    ),
    OutcomeCase(
        "own any only in another project",
        HOLDER,
        _guardrail_any_in_other_project,
        PROJECT_HOST_OPERATION,
        _guardrail,
        NOT_FOUND,
    ),
    OutcomeCase(
        "own any without the operation permission",
        HOLDER,
        _guardrail_any_without_manage,
        PROJECT_HOST_OPERATION,
        _guardrail,
        DENIED,
    ),
]


@pytest.mark.parametrize("case", OUTCOME_CASES, ids=lambda case: case.name)
def test_authorize_gives_the_relation_verdict_and_its_refusal_in_enforce(world, case):
    case.setup(world)

    assert _outcome(lambda: authorize(_context(case.subject_id), case.operation, case.target(world))) == case.expected


def test_an_allowed_object_target_returns_the_object_and_an_owned_record_target_returns_none(world):
    _view_grant_and_read(world)
    _host_verb_holder(world)

    on_object = authorize(_context(), ASSISTANT_READ, _assistant(world))
    on_record = authorize(_context(), GOVERNED_HOST_OPERATION, _mapping(world))

    assert on_object.object.id == ASSISTANT_ID
    assert (on_record.object, on_record.found, on_record.has_path) == (None, True, True)


def _missing_assistant(world: World) -> AuthorizeTarget:
    return ObjectTarget(Assistant, MISSING_ID)


def _missing_integration(world: World) -> AuthorizeTarget:
    return OwnedTarget(HostLessRecord, MISSING_ID)


def _read_only(world: World) -> None:
    _holds(world, HOLDER, "assistant:read", project=True)


def _stranger_with_mapping_manage(world: World) -> None:
    _holds(world, HOLDER, "mapping:manage", project=True)


NOT_FOUND_CASES = [
    OutcomeCase("missing object id", HOLDER, _read_only, ASSISTANT_READ, _missing_assistant, NOT_FOUND),
    OutcomeCase("no verb on the object", HOLDER, _read_only, ASSISTANT_READ, _assistant, NOT_FOUND),
    OutcomeCase(
        "governed host stranger",
        HOLDER,
        _stranger_with_mapping_manage,
        GOVERNED_HOST_OPERATION,
        _mapping,
        NOT_FOUND,
    ),
    OutcomeCase(
        "missing owned record for a platform any holder",
        HOLDER,
        _integration_delete_any,
        HOST_LESS_OPERATION,
        _missing_integration,
        NOT_FOUND,
    ),
]


@pytest.mark.parametrize("case", NOT_FOUND_CASES, ids=lambda case: case.name)
def test_with_no_not_found_an_object_or_owned_record_refusal_is_the_standard_404(world, case):
    case.setup(world)

    with pytest.raises(AcsNotFoundError) as caught:
        authorize(_context(case.subject_id), case.operation, case.target(world))

    assert (caught.value.code, caught.value.message, caught.value.details, caught.value.help) == STANDARD_NOT_FOUND


@pytest.mark.parametrize("allowed", [True, False], ids=["yes", "no"])
def test_refuse_off_returns_the_verdict_without_raising_in_enforce(world, allowed):
    if allowed:
        _member_with_create(world)

    decision = authorize(_context(), PROJECT_OPERATION, ProjectTarget(PROJECT), refuse=False)

    assert (decision.allowed, decision.object, decision.mode) == (allowed, None, AcsMode.ENFORCE)


def _raises_not_found(object_id: str):
    raise AssertionError(object_id)


def _raises_denied():
    raise AssertionError("denied")


@pytest.mark.parametrize(
    "refusal",
    [{"not_found": _raises_not_found}, {"denied": _raises_denied}],
    ids=["not_found", "denied"],
)
def test_refuse_off_with_a_refusal_argument_fails_before_the_mode_read(owned, captured_logs, refusal):
    with statements() as executed, pytest.raises(AcsError) as caught:
        authorize(_context(), ASSISTANT_READ, ObjectTarget(Assistant, ASSISTANT_ID), refuse=False, **refusal)

    _assert_one_check_failure(caught, captured_logs, _authorize_site(ASSISTANT_READ))
    assert executed == []


NO_CONTEXT_CALLS = {
    "gate": (GATE_SITE, lambda: facade.gate_decision(None, PLATFORM_PERMISSION, GATE_SITE)),
    "authorize": (
        _authorize_site(PLATFORM_OPERATION),
        lambda: authorize(None, PLATFORM_OPERATION, None),
    ),
    "authorize refuse off": (
        _authorize_site(PLATFORM_OPERATION),
        lambda: authorize(None, PLATFORM_OPERATION, None, refuse=False),
    ),
}


@pytest.mark.parametrize("call", sorted(NO_CONTEXT_CALLS))
def test_no_context_fails_before_the_mode_read(owned, captured_logs, call):
    site, run = NO_CONTEXT_CALLS[call]

    with statements() as executed, pytest.raises(AcsError) as caught:
        run()

    _assert_one_check_failure(caught, captured_logs, site)
    assert executed == []


def test_a_mode_read_error_fails_with_no_implementation_called(world, captured_logs):
    with world.engine.begin() as connection:
        connection.execute(text("DELETE FROM acs_mode"))

    with pytest.raises(AcsError) as caught:
        authorize(_context(), PLATFORM_OPERATION, None)

    _assert_one_check_failure(caught, captured_logs, _authorize_site(PLATFORM_OPERATION))


def test_a_shadow_mode_row_fails_with_no_implementation_called(world, captured_logs):
    set_mode(world.engine, AcsMode.SHADOW)

    with pytest.raises(AcsError) as caught:
        authorize(_context(), PLATFORM_OPERATION, None)

    _assert_one_check_failure(caught, captured_logs, _authorize_site(PLATFORM_OPERATION))


PROJECT_TARGET = ProjectTarget(PROJECT)
GUARDRAIL_TARGET = OwnedTarget(ProjectHostRecord, "x")
MISFITS = [
    ("unknown operation", "no-such.operation", None),
    ("object operation with a project target", ASSISTANT_READ, PROJECT_TARGET),
    ("prj operation with no target", PROJECT_OPERATION, None),
    ("untyped admin-scope operation with no target", LLM_KEY_OPERATION, None),
    ("own operation with a project target", PROJECT_HOST_OPERATION, PROJECT_TARGET),
    ("plt operation with a project target", PLATFORM_OPERATION, PROJECT_TARGET),
    ("plt operation with an object target", PLATFORM_OPERATION, ObjectTarget(Assistant, ASSISTANT_ID)),
    ("own record of a model with no owned class", PROJECT_HOST_OPERATION, OwnedTarget(Assistant, "x")),
    ("object operation with an owned record target", ASSISTANT_READ, GUARDRAIL_TARGET),
    ("object target of an unregistered model", ASSISTANT_READ, ObjectTarget(ProjectHostRecord, "x")),
    ("own operation of another owned class", HOST_LESS_OPERATION, GUARDRAIL_TARGET),
]


@pytest.mark.parametrize(("name", "operation", "target"), MISFITS, ids=[name for name, _, _ in MISFITS])
def test_a_target_that_does_not_fit_the_operation_fails_before_the_mode_read(
    owned, captured_logs, name, operation, target
):
    with statements() as executed, pytest.raises(AcsError) as caught:
        authorize(_context(), operation, target)

    _assert_one_check_failure(caught, captured_logs, _authorize_site(operation))
    assert executed == []


def test_a_target_of_a_shape_authorize_does_not_take_fails_before_the_mode_read(owned, captured_logs):
    with statements() as executed, pytest.raises(AcsError) as caught:
        authorize(_context(), ASSISTANT_READ, Target(ObjectType.ASSISTANT, ASSISTANT_ID))

    _assert_one_check_failure(caught, captured_logs, _authorize_site(ASSISTANT_READ))
    assert executed == []


def test_a_gate_of_an_object_permission_fails_before_the_mode_read(owned, captured_logs):
    with statements() as executed, pytest.raises(AcsError) as caught:
        facade.gate_decision(_context(), "assistant:read", GATE_SITE)

    _assert_one_check_failure(caught, captured_logs, GATE_SITE)
    assert executed == []


def test_authorize_finds_an_owned_record_inserted_and_not_committed_in_the_transaction(world):
    _owner_integration_delete(world)

    with pytest.raises(LookupError), transactional_session() as session:
        record = Settings(
            id=str(uuid4()),
            user_id=OWNER,
            project_name="personal",
            alias="uncommitted integration",
            credential_type=CredentialTypes.JIRA,
            setting_type=SettingType.USER,
        )
        session.add(record)
        session.flush()
        record_id = record.id
        decision = authorize(_context(OWNER), HOST_LESS_OPERATION, OwnedTarget(HostLessRecord, record_id))
        raise LookupError(decision.allowed)

    with pytest.raises(AcsNotFoundError):
        authorize(_context(OWNER), HOST_LESS_OPERATION, OwnedTarget(HostLessRecord, record_id))
    assert decision.allowed is True


FIRST_DECISIONS = {
    "object form": lambda: facade.check(
        get_request_context(),
        ASSISTANT_READ,
        Target(ObjectType.ASSISTANT, ASSISTANT_ID),
        "/v1/assistants/id/{assistant_id}",
        model=Assistant,
    ),
    "gate": lambda: facade.gate_decision(get_request_context(), PLATFORM_PERMISSION, GATE_SITE),
}


@pytest.mark.parametrize("first", sorted(FIRST_DECISIONS))
def test_authorize_with_the_request_context_reads_the_mode_once_per_request(world, first):
    token = set_request_context(_context())
    try:
        with statements() as executed:
            FIRST_DECISIONS[first]()
            authorize(get_request_context(), PLATFORM_OPERATION, None, refuse=False)
    finally:
        reset_request_context(token)

    assert len(mode_reads(executed)) == 1


ONE_STATEMENT_DECISIONS = {
    "gate": lambda world: facade.gate_decision(_context(), PLATFORM_PERMISSION, GATE_SITE),
    "no target": lambda world: authorize(_context(), PLATFORM_OPERATION, None, refuse=False),
    "project target": lambda world: authorize(_context(), PROJECT_OPERATION, _alpha(world), refuse=False),
    "object target": lambda world: authorize(_context(), ASSISTANT_READ, _assistant(world), refuse=False),
    "owned record target": lambda world: authorize(
        _context(OWNER), HOST_LESS_OPERATION, _integration(world), refuse=False
    ),
}


@pytest.mark.parametrize("decision", sorted(ONE_STATEMENT_DECISIONS))
def test_each_decision_runs_one_statement_after_the_mode_read_in_enforce(world, decision):
    with statements() as executed:
        ONE_STATEMENT_DECISIONS[decision](world)

    assert len(executed) == 2
    assert mode_reads(executed) == executed[:1]


class _RaisingImplementation:
    def check_context(self, context, operation, project_name) -> bool:
        raise RuntimeError("context check broke")

    def check_owned(self, context, operation, target, owned):
        raise RuntimeError("owned check broke")


RAISING_CALLS = {
    "context": lambda world: authorize(_context(), PLATFORM_OPERATION, None),
    "owned record": lambda world: authorize(_context(OWNER), HOST_LESS_OPERATION, _integration(world)),
}


@pytest.mark.parametrize("call", sorted(RAISING_CALLS))
def test_a_failure_inside_the_check_is_the_acs_500_in_enforce(world, monkeypatch, captured_logs, call):
    monkeypatch.setattr(facade, "_implementations", {AcsMode.ENFORCE: _RaisingImplementation()})

    with pytest.raises(AcsError) as caught:
        RAISING_CALLS[call](world)

    assert caught.value.code == 500
    assert len(_check_failures(captured_logs)) == 1


@pytest.mark.parametrize("call", sorted(RAISING_CALLS))
def test_a_failure_inside_the_check_passes_through_in_legacy(world, monkeypatch, captured_logs, call):
    set_mode(world.engine, AcsMode.LEGACY)
    monkeypatch.setattr(facade, "_implementations", {AcsMode.LEGACY: _RaisingImplementation()})

    with pytest.raises(RuntimeError, match="check broke"):
        RAISING_CALLS[call](world)

    assert _check_failures(captured_logs) == []


def _first_service():
    return authorize(None, PLATFORM_OPERATION, None)


def _second_service():
    return authorize(None, PLATFORM_OPERATION, None)


def test_the_acs_500_of_authorize_names_the_line_that_called_it(world, captured_logs):
    for service in (_first_service, _second_service):
        with pytest.raises(AcsError):
            service()

    first, second = (record.message for record in _check_failures(captured_logs))
    assert f"site={_authorize_site(PLATFORM_OPERATION)}" in first
    assert "in _first_service," in first
    assert "in _second_service," in second


CONVERSATION_ID = "authorize-conversation"
CONVERSATION_READ = "conversation.read"
ANONYMOUS = "anonymous"
SYSTEM = "system"


def _conversation(world: World) -> AuthorizeTarget:
    return ObjectTarget(Conversation, CONVERSATION_ID)


def _personal_integration(world: World) -> AuthorizeTarget:
    return OwnedTarget(Settings, world.integration_id)


def _missing_personal_integration(world: World) -> AuthorizeTarget:
    return OwnedTarget(Settings, MISSING_ID)


@pytest.fixture
def legacy_label_world(world, monkeypatch) -> World:
    declare_test_label(monkeypatch, OWNED_REGISTRY)
    set_mode(world.engine, AcsMode.LEGACY)
    save_conversation(id=CONVERSATION_ID)
    return world


def _decide_without_user(subject: str, call: Callable[[AcsContext], Any]) -> Any:
    if subject == ANONYMOUS:
        return call(make_anonymous_context("corr", stream=False))
    with system_context(TEST_LABEL) as context:
        return call(context)


class NoUserCase(NamedTuple):
    name: str
    subject: str
    operation: str
    target: Callable[[World], AuthorizeTarget]
    expected: str


NO_USER_LEGACY_CASES = [
    NoUserCase(
        "anonymous on a non-anonymous operation with no target", ANONYMOUS, PLATFORM_OPERATION, _no_target, DENIED
    ),
    NoUserCase("anonymous on an anonymous operation with no target", ANONYMOUS, "public.read", _no_target, ALLOWED),
    NoUserCase("anonymous on a conversation read", ANONYMOUS, CONVERSATION_READ, _conversation, NOT_FOUND),
    NoUserCase(
        "anonymous on an owned record", ANONYMOUS, LISTED_OWNED_OPERATION.name, _personal_integration, NOT_FOUND
    ),
    NoUserCase(
        "system on a listed operation with no target", SYSTEM, LISTED_CONTEXT_OPERATION.name, _no_target, ALLOWED
    ),
    NoUserCase(
        "system on an unlisted operation with no target", SYSTEM, CONVERSATION_ADMIN_OPERATION, _no_target, DENIED
    ),
    NoUserCase("system on a listed assistant operation", SYSTEM, LISTED_ASSISTANT_OPERATION.name, _assistant, ALLOWED),
    NoUserCase("system on an unlisted object operation", SYSTEM, ASSISTANT_UPDATE, _assistant, NOT_FOUND),
    NoUserCase("system on a missing object", SYSTEM, LISTED_ASSISTANT_OPERATION.name, _missing_assistant, NOT_FOUND),
    NoUserCase(
        "system on a listed owned operation", SYSTEM, LISTED_OWNED_OPERATION.name, _personal_integration, ALLOWED
    ),
    NoUserCase(
        "system on an unlisted owned operation",
        SYSTEM,
        HOST_LESS_OPERATION_WITH_NO_ANY,
        _personal_integration,
        NOT_FOUND,
    ),
    NoUserCase(
        "system on a listed owned operation of a missing record",
        SYSTEM,
        LISTED_OWNED_OPERATION.name,
        _missing_personal_integration,
        NOT_FOUND,
    ),
]


@pytest.mark.parametrize("case", NO_USER_LEGACY_CASES, ids=lambda case: case.name)
def test_in_legacy_a_subject_with_no_user_gets_its_rule_and_the_standard_refusals(legacy_label_world, case):
    target = case.target(legacy_label_world)

    outcome = _decide_without_user(
        case.subject, lambda context: _outcome(lambda: authorize(context, case.operation, target))
    )

    assert outcome == case.expected


class _SiteRefusal(Exception):
    pass


def _site_denied() -> NoReturn:
    raise _SiteRefusal("denied")


def _site_not_found(object_id: str) -> NoReturn:
    raise _SiteRefusal(f"not found {object_id}")


@pytest.mark.parametrize(
    ("subject", "operation", "target", "refusal"),
    [
        (ANONYMOUS, LISTED_OWNED_OPERATION.name, _personal_integration, "denied"),
        (SYSTEM, LISTED_ASSISTANT_OPERATION.name, _missing_assistant, f"not found {MISSING_ID}"),
    ],
    ids=["anonymous on an owned record", "system on a missing object"],
)
def test_in_legacy_a_subject_with_no_user_gets_the_refusal_of_its_site(
    legacy_label_world, subject, operation, target, refusal
):
    resolved = target(legacy_label_world)

    with pytest.raises(_SiteRefusal) as caught:
        _decide_without_user(
            subject,
            lambda context: authorize(context, operation, resolved, not_found=_site_not_found, denied=_site_denied),
        )

    assert str(caught.value) == refusal


def test_in_legacy_a_system_label_is_allowed_a_listed_object_operation_with_no_verb(legacy_label_world):
    decision = _decide_without_user(
        SYSTEM, lambda context: authorize(context, LISTED_ASSISTANT_OPERATION.name, _assistant(legacy_label_world))
    )

    assert (decision.allowed, decision.found, decision.verbs, decision.mode) == (
        True,
        True,
        frozenset(),
        AcsMode.LEGACY,
    )
    assert decision.object.id == ASSISTANT_ID


def test_in_legacy_a_system_label_is_allowed_a_listed_owned_operation_with_no_path(legacy_label_world):
    decision = _decide_without_user(
        SYSTEM,
        lambda context: authorize(context, LISTED_OWNED_OPERATION.name, _personal_integration(legacy_label_world)),
    )

    assert (decision.found, decision.has_path, decision.allowed, decision.mode) == (True, False, True, AcsMode.LEGACY)


def test_a_system_context_reads_the_mode_again_in_each_transaction(legacy_label_world):
    with system_context(TEST_LABEL) as context:
        with transactional_session():
            first = authorize(context, LISTED_CONTEXT_OPERATION.name, None)
        set_mode(legacy_label_world.engine, AcsMode.ENFORCE)
        with transactional_session():
            second = authorize(context, LISTED_CONTEXT_OPERATION.name, None)

    assert (first.allowed, first.mode) == (True, AcsMode.LEGACY)
    assert (second.allowed, second.mode) == (True, AcsMode.ENFORCE)
