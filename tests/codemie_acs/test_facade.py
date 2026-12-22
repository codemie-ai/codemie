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

import dataclasses
import logging

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import or_, select, text
from sqlalchemy.dialects import postgresql

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import CreatedByUser
from codemie.rest_api.main import app as main_app
from codemie.rest_api.models.admin_global_default import AdminGlobalDefault
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.usage.assistant_user_mapping import AssistantUserMapping
from codemie.rest_api.routers.utils import raise_assistant_not_found, raise_assistant_view_denied
from codemie.rest_api.security.authentication import authenticate, finish_authentication
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.legacy.adapter import LegacyAdapter
from codemie_acs.rest_api import security
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.context import (
    AcsContext,
    AcsTime,
    make_anonymous_context,
    make_context,
    set_request_context,
)
from codemie_acs.service.decision import (
    NO_HOOK,
    ListAccess,
    ObjectDecision,
    ObjectVerdict,
    PageRow,
    Target,
    user_abilities,
)
from codemie_acs.service.errors import AcsError, raise_check_failed
from codemie_acs.service.native import NativeImplementation
from codemie_acs.service.registry import object_operation_verb
from codemie_acs.service.registry.catalog import PERMISSIONS
from codemie_acs.service.system_context import system_context
from codemie_acs.service.registry.operations import OPERATIONS
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.testing import AcsSeam, acs_seam
from codemie_acs.vocabulary import ObjectType, PermissionClass, Verb
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from tests.codemie_acs.acs_rows import add_subject, assign_permissions
from tests.codemie_acs.capture import Logged, mode_reads, set_mode, statements
from tests.codemie_acs.legacy_rows import save_assistant, save_conversation
from tests.codemie_acs.login import load_user
from tests.codemie_acs.owned_classes import GOVERNED_HOST_OPERATION, declare_owned_classes
from tests.codemie_acs.seed import seed
from tests.codemie_acs.test_registrations import MODELS as MODELS_BY_TYPE

SITE = "/v1/assistants/id/{assistant_id}"
ROUTE = "/acs-form-a/{assistant_id}"
LIST_SITE = "/v1/assistants"
LIST_ROUTE = "/acs-form-d"
READER = User(id="reader", username="reader", name="Reader")
EXTERNAL_READER = User(
    id="external", username="external", name="External", project_names=["beta"], user_type=config.EXTERNAL_USER_TYPE
)
CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
FORM = security.Authorized(Assistant, "assistant.read", raise_assistant_not_found, raise_assistant_view_denied)


def _is_templates_scope(request: Request) -> bool:
    return request.query_params.get("scope") == "templates"


LIST_FORM = security.Visible(Assistant, "assistant.list", unless=_is_templates_scope)


def _check_failures(records: list[Logged]) -> list[Logged]:
    return [r for r in records if r.message.startswith("acs_check_failed:")]


def _errors(records: list[Logged]) -> list[Logged]:
    return [r for r in records if r.level >= logging.ERROR]


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


@pytest.fixture
def owner(seeded) -> User:
    return load_user(seeded.users["O"])


def _check(context, assistant_id: str):
    return facade.check(context, "assistant.read", Target("assistant", assistant_id), SITE, model=Assistant)


def _assistant_reads(executed: list[str]) -> list[str]:
    return [s for s in executed if "assistants" in s]


def test_deleted_mode_row_fails(seeded, owner, sync_engine, captured_logs):
    with sync_engine.begin() as conn:
        conn.execute(text("DELETE FROM acs_mode"))

    with statements() as executed, pytest.raises(AcsError):
        _check(make_context(owner, "corr"), seeded.assistant_id("P"))

    assert len(_check_failures(captured_logs)) == 1
    assert _assistant_reads(executed) == []


def test_unknown_mode_value_fails(seeded, owner, sync_engine, captured_logs):
    with sync_engine.begin() as conn:
        conn.execute(text("ALTER TABLE acs_mode DROP CONSTRAINT acs_mode_mode_valid"))
        conn.execute(text("UPDATE acs_mode SET mode = 'later'"))

    with statements() as executed, pytest.raises(AcsError):
        _check(make_context(owner, "corr"), seeded.assistant_id("P"))

    assert len(_check_failures(captured_logs)) == 1
    assert _assistant_reads(executed) == []


def test_filled_time_part_wins_over_the_row_and_reads_no_row(seeded, owner, sync_engine):
    set_mode(sync_engine, AcsMode.ENFORCE)
    context = make_context(owner, "corr")
    context.time.get_or_fill(lambda: AcsTime(AcsMode.LEGACY, 1, None))

    with statements() as executed:
        decision = _check(context, seeded.assistant_id("P"))

    assert decision.allowed is True
    assert user_abilities(decision) == ["read", "write", "delete"]
    assert [s for s in executed if "acs_mode" in s] == []


def test_unfilled_time_part_is_filled_from_the_row(seeded, owner):
    context = make_context(owner, "corr")

    _check(context, seeded.assistant_id("P"))

    assert context.time.value == AcsTime(AcsMode.LEGACY, 1, None)


@acs_seam(mode=AcsMode.ENFORCE)
def test_under_the_seam_a_check_on_a_stream_context_takes_the_seam_mode_and_reads_no_row(seeded, owner):
    context = make_context(owner, "corr", stream=True)

    with statements() as executed:
        decision = _check(context, seeded.assistant_id("P"))

    assert decision.mode is AcsMode.ENFORCE
    assert decision.allowed is True
    assert mode_reads(executed) == []
    assert context.time is None


_REGISTERED_TYPES = frozenset(rule.type for rule in TYPE_RULES if rule.table is not None)
_CLASSES = {entry.code: entry.permission_class for entry in PERMISSIONS}
_TYPED_OPERATIONS = [entry for entry in OPERATIONS if entry.type in _REGISTERED_TYPES and entry.verb is not None]


def _operations_of_class(permission_class: PermissionClass) -> list[tuple[str, str]]:
    return sorted(
        (entry.name, entry.type.value)
        for entry in _TYPED_OPERATIONS
        if _CLASSES[entry.permission_code] is permission_class
    )


OBJECT_OPERATIONS = _operations_of_class(PermissionClass.OBJECT)
OWNED_RECORD_OPERATIONS = _operations_of_class(PermissionClass.OWNED_RECORD)


def test_the_object_gate_takes_every_object_operation_of_a_registered_type_and_no_owned_record_operation():
    taken = {(key.name, key.type.value) for key in SHIPPED_REGISTRY.object_operation_verbs}

    assert taken == set(OBJECT_OPERATIONS)
    assert all(object_operation_verb(target_type, name) is not None for name, target_type in OBJECT_OPERATIONS)
    assert all(object_operation_verb(target_type, name) is None for name, target_type in OWNED_RECORD_OPERATIONS)
    assert OWNED_RECORD_OPERATIONS


@pytest.mark.parametrize(
    ("name", "target_type"),
    [
        ("skill.read", "assistant"),
        ("read", "assistant"),
        ("conversation.read-by-link", "conversation"),
        ("guardrail.read", "guardrail"),
        ("mapping.manage", "assistant"),
    ],
    ids=[
        "operation-of-another-type",
        "short-name",
        "operation-without-a-verb",
        "type-without-a-registration",
        "owned-record-operation",
    ],
)
def test_the_object_gate_refuses_an_operation_it_cannot_check(name, target_type, captured_logs):
    with statements() as executed, pytest.raises(AcsError) as caught:
        facade.check(make_context(READER, "corr"), name, Target(target_type, "x1"), SITE, model=Assistant)

    assert caught.value.code == 500
    assert caught.value.message == CHECK_FAILED["error"]["message"]
    assert len(_check_failures(captured_logs)) == 1
    assert len(_errors(captured_logs)) == 1
    assert executed == []


def test_install_twice_registers_once():
    adapter = facade.implementation(AcsMode.LEGACY)
    native = facade.implementation(AcsMode.ACTIVATING)

    bootstrap.install()
    bootstrap.install(main_app)

    assert isinstance(adapter, LegacyAdapter)
    assert isinstance(native, NativeImplementation)
    assert facade.implementation(AcsMode.LEGACY) is adapter
    assert [facade.implementation(mode) for mode in AcsMode] == [adapter, None, native, native]


def test_a_flagged_form_is_not_the_dependency_of_the_unflagged_one():
    from codemie.rest_api.routers.assistant.catalog import assistant_read_access

    flagged = dataclasses.replace(assistant_read_access, stream=True)

    assert assistant_read_access.stream is False
    assert flagged != assistant_read_access
    assert flagged == dataclasses.replace(assistant_read_access, stream=True)


def test_forms_built_from_equal_arguments_are_one_dependency():
    from codemie.rest_api.routers.assistant.catalog import assistant_read_access

    rebuilt = security.Authorized(Assistant, "assistant.read", raise_assistant_not_found, raise_assistant_view_denied)

    assert rebuilt == assistant_read_access
    assert hash(rebuilt) == hash(assistant_read_access)
    assert {rebuilt: "override"}[assistant_read_access] == "override"


class _FixedImplementation:
    def __init__(self, decision: ObjectVerdict) -> None:
        self.decision = decision
        self.models: list = []

    def check_object(self, context, operation, target, model) -> ObjectVerdict:
        self.models.append(model)
        return self.decision


def _test_app(user: User, with_context: bool) -> FastAPI:
    test_app = FastAPI()
    test_app.add_exception_handler(ExtendedHTTPException, main_app.exception_handlers[ExtendedHTTPException])
    bootstrap.install(test_app)

    async def bare(request: Request) -> User:
        return user

    async def with_ending(request: Request) -> User:
        return finish_authentication(request, user)

    test_app.dependency_overrides[authenticate] = with_ending if with_context else bare
    return test_app


def _form_a_client(user: User, with_context: bool, form: security.Authorized = FORM, route: str = ROUTE) -> TestClient:
    test_app = _test_app(user, with_context)

    @test_app.get(route)
    def read(decision: ObjectDecision = Depends(form)):
        return {"abilities": user_abilities(decision)}

    return TestClient(test_app)


@pytest.mark.parametrize(
    ("verbs", "allowed"),
    [(frozenset(), True), (frozenset(Verb), False)],
    ids=["allow-without-a-verb", "deny-with-every-verb"],
)
def test_facade_keeps_the_result_of_the_implementation(verbs, allowed, seeded, owner, monkeypatch):
    returned = ObjectVerdict(object=object(), found=True, verbs=verbs, allowed=allowed)
    monkeypatch.setattr(facade, "_implementations", {AcsMode.LEGACY: _FixedImplementation(returned)})

    decision = _check(make_context(owner, "corr"), seeded.assistant_id("P"))

    assert decision.allowed is allowed
    assert decision.verbs == verbs


def test_form_a_without_context_gives_500(seeded, owner, captured_logs):
    response = _form_a_client(owner, with_context=False).get(ROUTE.format(assistant_id=seeded.assistant_id("P")))

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert _errors(captured_logs) == _check_failures(captured_logs)
    assert len(_check_failures(captured_logs)) == 1
    assert ROUTE in _check_failures(captured_logs)[0].message


def test_form_a_whose_named_id_parameter_is_not_in_the_path_gives_500(seeded, owner, captured_logs):
    form = dataclasses.replace(FORM, id_param="slug")
    client = _form_a_client(owner, with_context=True, form=form)

    with statements() as executed:
        response = client.get(ROUTE.format(assistant_id=seeded.assistant_id("P")))

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert len(_check_failures(captured_logs)) == 1
    assert _assistant_reads(executed) == []


def test_form_of_an_unregistered_model_gives_500(seeded, owner, captured_logs):
    form = security.Authorized(
        AdminGlobalDefault, "admin-default.read", raise_assistant_not_found, raise_assistant_view_denied
    )
    client = _form_a_client(owner, with_context=True, form=form)

    with statements() as executed:
        response = client.get(ROUTE.format(assistant_id=seeded.assistant_id("P")))

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert _errors(captured_logs) == _check_failures(captured_logs)
    assert len(_check_failures(captured_logs)) == 1
    assert ROUTE in _check_failures(captured_logs)[0].message
    assert executed == []


def _sql(element) -> str:
    return str(element.compile(dialect=postgresql.dialect()))


def _visible(context, operation: str = "assistant.list"):
    return facade.visible(context, operation, LIST_SITE, model=Assistant)


def _form_d_client(user: User, with_context: bool, form: security.Visible = LIST_FORM) -> TestClient:
    test_app = _test_app(user, with_context)

    @test_app.get(LIST_ROUTE)
    def index(access: ListAccess | None = Depends(form)):
        return {"filter": None if access is None else _sql(access.arms[0])}

    return TestClient(test_app)


def _assert_one_list_failure(response, captured_logs) -> None:
    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert _errors(captured_logs) == _check_failures(captured_logs)
    assert len(_check_failures(captured_logs)) == 1
    assert LIST_ROUTE in _check_failures(captured_logs)[0].message


def test_visible_gives_500_without_context(captured_logs):
    with statements() as executed:
        response = _form_d_client(READER, with_context=False).get(LIST_ROUTE)

    _assert_one_list_failure(response, captured_logs)
    assert executed == []


def test_visible_for_an_operation_of_another_type_gives_500(captured_logs):
    with statements() as executed, pytest.raises(AcsError):
        _visible(make_context(READER, "corr"), operation="workflow.list")

    assert len(_check_failures(captured_logs)) == 1
    assert executed == []


@pytest.mark.parametrize("operation", ["assistant.read", "assistant.update", "conversation.admin-list"])
def test_visible_for_an_operation_of_the_type_that_is_not_its_list_gives_500(operation, captured_logs):
    with statements() as executed, pytest.raises(AcsError):
        _visible(make_context(READER, "corr"), operation=operation)

    assert len(_check_failures(captured_logs)) == 1
    assert executed == []


@pytest.mark.parametrize(
    ("model", "operation"),
    [(Assistant, "conversation.admin-list"), (Conversation, "conversation.admin-read")],
    ids=["admin list on the assistant", "admin read on the conversation"],
)
def test_visible_for_an_admin_operation_of_another_model_gives_500_before_the_mode_read(
    model, operation, captured_logs
):
    with statements() as executed, pytest.raises(AcsError):
        facade.visible(make_context(READER, "corr"), operation, LIST_SITE, model=model)

    assert len(_check_failures(captured_logs)) == 1
    assert executed == []


def test_visible_for_the_admin_list_gives_all_rows_to_a_platform_holder_and_no_page_values(sync_engine, captured_logs):
    set_mode(sync_engine, AcsMode.ENFORCE)
    sync(SHIPPED_REGISTRY)
    add_subject(sync_engine, READER.id)
    assign_permissions(sync_engine, READER.id, ["conversation:admin-list"])
    saved = {str(save_conversation().id), str(save_conversation().id)}

    access = facade.visible(make_context(READER, "corr"), "conversation.admin-list", LIST_SITE, model=Conversation)
    with sync_engine.connect() as connection:
        rows = connection.execute(select(Conversation.id).where(or_(*access.arms)), access.params).scalars()
        listed = {str(row) for row in rows}

    assert listed == saved
    with pytest.raises(AcsError):
        facade.page_user_abilities(access, [PageRow(item=None)])
    assert len(_check_failures(captured_logs)) == 1
    assert LIST_SITE in _check_failures(captured_logs)[0].message


def test_a_legacy_list_of_a_type_an_admin_list_or_an_owned_class_with_no_legacy_filter_gives_500_with_one_log_line(
    sync_engine, monkeypatch, captured_logs
):
    set_mode(sync_engine, AcsMode.LEGACY)
    declare_owned_classes(monkeypatch)
    for model, operation in (
        (MODELS_BY_TYPE[ObjectType.WORKFLOW], "workflow.list"),
        (Conversation, "conversation.admin-list"),
        (AssistantUserMapping, GOVERNED_HOST_OPERATION),
    ):
        with pytest.raises(AcsError):
            facade.visible(make_context(READER, "corr"), operation, LIST_SITE, model=model)

    failures = _check_failures(captured_logs)
    assert len(failures) == 3
    assert all(LIST_SITE in failure.message for failure in failures)


@pytest.mark.parametrize("mode", [AcsMode.LEGACY, AcsMode.ENFORCE])
def test_list_text_gives_the_text_of_the_mode_for_the_assistant_list(mode, sync_engine):
    set_mode(sync_engine, mode)
    created = save_assistant(created_by=CreatedByUser(id=READER.id, username=READER.username, name=READER.name))
    row = PageRow(item=created, verbs=["VIEW", "USE", "EDIT", "MANAGE"])

    raw = facade.list_text(make_context(READER, "corr"), "assistant.list", LIST_SITE, model=Assistant)

    assert raw.filter.startswith("(")
    assert raw.path_term.startswith("(")
    assert raw.marketplace_limit.startswith("(")
    assert (raw.hook is NO_HOOK) is (mode is AcsMode.LEGACY)
    assert (raw.columns == {}) is (mode is AcsMode.LEGACY)
    assert facade.page_user_abilities(raw, [row]) == [["read", "write", "delete"]]


@pytest.mark.parametrize(
    ("model", "operation"),
    [
        (Assistant, "workflow.list"),
        (Assistant, "conversation.admin-list"),
        (Conversation, "conversation.admin-read"),
    ],
)
def test_list_text_for_a_mismatched_pairing_gives_500_before_the_mode_read(model, operation, captured_logs):
    with statements() as executed, pytest.raises(AcsError):
        facade.list_text(make_context(READER, "corr"), operation, LIST_SITE, model=model)

    assert len(_check_failures(captured_logs)) == 1
    assert executed == []


def test_list_text_with_no_legacy_filter_gives_500_with_one_log_line(sync_engine, monkeypatch, captured_logs):
    set_mode(sync_engine, AcsMode.LEGACY)
    declare_owned_classes(monkeypatch)

    for model, operation in (
        (Conversation, "conversation.admin-list"),
        (AssistantUserMapping, GOVERNED_HOST_OPERATION),
        (MODELS_BY_TYPE[ObjectType.WORKFLOW], "workflow.list"),
    ):
        with pytest.raises(AcsError):
            facade.list_text(make_context(READER, "corr"), operation, LIST_SITE, model=model)

    assert len(_check_failures(captured_logs)) == 3


@pytest.mark.parametrize(
    ("mode", "verdict", "verbs", "expected_filter", "expected_limit", "expected_verbs"),
    [
        (AcsMode.LEGACY, True, None, "true", True, None),
        (AcsMode.LEGACY, False, None, "false", True, None),
        (AcsMode.LEGACY, False, ["use"], "true", True, None),
        (AcsMode.LEGACY, True, [], "false", True, None),
        (AcsMode.ACTIVATING, True, None, "true", False, "CAST(ARRAY['VIEW', 'USE', 'EDIT', 'MANAGE'] AS TEXT[])"),
        (AcsMode.ACTIVATING, False, ["manage", "view"], "true", False, "CAST(ARRAY['VIEW', 'MANAGE'] AS TEXT[])"),
        (AcsMode.ENFORCE, False, None, "false", False, "CAST(ARRAY[] AS TEXT[])"),
    ],
)
def test_seam_list_access(mode, verdict, verbs, expected_filter, expected_limit, expected_verbs):
    with acs_seam(verdict=verdict, verbs=verbs, mode=mode), statements() as executed:
        access = _visible(make_context(EXTERNAL_READER, "corr"))

    assert _sql(access.arms[0]) == expected_filter
    assert _sql(access.path_term) == "false"
    assert (access.verbs is None) is (expected_verbs is None)
    assert expected_verbs is None or _sql(access.verbs) == expected_verbs
    assert access.params == {}
    assert (access.operations is None) is (access.fields is None) is (mode is AcsMode.LEGACY)
    assert _sql(access.marketplace_limit).startswith("assistants.project IN") is expected_limit
    assert access.hook is NO_HOOK
    assert executed == []


def test_seam_admin_list_access_has_the_native_shape():
    context = make_context(READER, "corr")
    operation = "conversation.admin-list"
    seam = AcsSeam(verdict=True, verbs=None, mode=AcsMode.ENFORCE, after_revert=False)

    with statements() as executed:
        accesses = [
            implementation.list_access(context, ObjectType.CONVERSATION, operation, Conversation)
            for implementation in (seam, NativeImplementation())
        ]

    for access in accesses:
        assert _sql(access.path_term) == "false"
        assert _sql(access.marketplace_limit) == "true"
        assert (access.verbs, access.operations, access.fields, access.page_reader) == (None, None, None, None)
    assert executed == []


@pytest.mark.parametrize(
    ("target", "operation", "model"),
    [
        (ObjectType.ASSISTANT, "assistant.list", Assistant),
        (ObjectType.CONVERSATION, "conversation.admin-list", Conversation),
    ],
    ids=["assistant-list", "admin-list"],
)
def test_seam_list_text_has_the_column_keys_of_the_native_text(target, operation, model, sync_engine):
    context = make_context(READER, "corr")
    seam = AcsSeam(verdict=True, verbs=None, mode=AcsMode.ENFORCE, after_revert=False)

    texts = [
        implementation.list_text(context, target, operation, model) for implementation in (seam, NativeImplementation())
    ]

    assert set(texts[0].columns) == set(texts[1].columns)


def test_the_list_statement_timeout_setting_rejects_below_1():
    settings = type(config)

    assert settings(ACS_LIST_STATEMENT_TIMEOUT_MS=1).ACS_LIST_STATEMENT_TIMEOUT_MS == 1
    with pytest.raises(ValidationError):
        settings(ACS_LIST_STATEMENT_TIMEOUT_MS=0)


NO_USER_CAUSE = "cause=subject has no user,"
NO_CONTEXT_CAUSE = "cause=no request context,"
SHIPPED_SYSTEM_LABEL = SHIPPED_REGISTRY.system_authorities[0].label


def _subject_context(subject: str) -> AcsContext | None:
    if subject == "anonymous":
        return make_anonymous_context("corr", stream=False)
    if subject == "system":
        with system_context(SHIPPED_SYSTEM_LABEL) as context:
            return context
    return None


SUBJECT_CAUSES = {"anonymous": NO_USER_CAUSE, "system": NO_USER_CAUSE, "no context": NO_CONTEXT_CAUSE}


def _subject_app(context: AcsContext | None) -> FastAPI:
    test_app = FastAPI()
    test_app.add_exception_handler(ExtendedHTTPException, main_app.exception_handlers[ExtendedHTTPException])
    bootstrap.install(test_app)

    async def with_subject(request: Request) -> User:
        if context is not None:
            set_request_context(context)
        return READER

    test_app.dependency_overrides[authenticate] = with_subject
    return test_app


def _assert_one_refusal(response, captured_logs, route: str, cause: str) -> None:
    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    failures = _check_failures(captured_logs)
    assert _errors(captured_logs) == failures
    assert len(failures) == 1
    assert route in failures[0].message
    assert cause in failures[0].message


@pytest.mark.parametrize("subject", sorted(SUBJECT_CAUSES))
def test_the_object_form_refuses_a_subject_with_no_user_or_no_context(subject, captured_logs):
    test_app = _subject_app(_subject_context(subject))

    @test_app.get(ROUTE)
    def read(decision: ObjectDecision = Depends(FORM)):
        return {"abilities": user_abilities(decision)}

    response = TestClient(test_app).get(ROUTE.format(assistant_id="any-assistant"))

    _assert_one_refusal(response, captured_logs, ROUTE, SUBJECT_CAUSES[subject])


@pytest.mark.parametrize("subject", sorted(SUBJECT_CAUSES))
def test_the_list_form_refuses_a_subject_with_no_user_or_no_context(subject, captured_logs):
    test_app = _subject_app(_subject_context(subject))

    @test_app.get(LIST_ROUTE)
    def index(access: ListAccess | None = Depends(LIST_FORM)):
        return {"listed": access is not None}

    response = TestClient(test_app).get(LIST_ROUTE)

    _assert_one_refusal(response, captured_logs, LIST_ROUTE, SUBJECT_CAUSES[subject])


@pytest.mark.parametrize("subject", sorted(SUBJECT_CAUSES))
def test_list_text_refuses_a_subject_with_no_user_or_no_context(subject, captured_logs):
    with pytest.raises(AcsError) as caught:
        facade.list_text(_subject_context(subject), "assistant.list", LIST_SITE, model=Assistant)

    assert (caught.value.code, caught.value.message) == (500, "Access check failed")
    failures = _check_failures(captured_logs)
    assert len(failures) == 1
    assert LIST_SITE in failures[0].message
    assert SUBJECT_CAUSES[subject] in failures[0].message


class _FailingImplementation:
    def check_object(self, context, operation, target, model) -> ObjectVerdict:
        raise_check_failed(SITE, "inner failure")


def test_an_acs_error_from_the_implementation_in_enforce_passes_through_with_one_log_line(
    seeded, owner, sync_engine, monkeypatch, captured_logs
):
    set_mode(sync_engine, AcsMode.ENFORCE)
    monkeypatch.setattr(facade, "_implementations", {AcsMode.ENFORCE: _FailingImplementation()})

    with pytest.raises(AcsError):
        _check(make_context(owner, "corr"), seeded.assistant_id("P"))

    assert len(_check_failures(captured_logs)) == 1
    assert "cause=inner failure" in _check_failures(captured_logs)[0].message
