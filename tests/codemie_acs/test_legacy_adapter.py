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
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import or_, select, text

from codemie.configs import config
from codemie.core.ability import Ability, Action
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.guardrail import Guardrail
from codemie.rest_api.security.user import User
from codemie.service.assistant.list_access import default_list_access
from codemie_acs.legacy import adapter as legacy_adapter
from codemie_acs.legacy.adapter import LegacyAdapter, legacy_verbs
from codemie_acs.repository import relation
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.authorize import authorize
from codemie_acs.service.codes import AcsDenialError
from codemie_acs.service.context import make_anonymous_context, make_context
from codemie_acs.service.decision import (
    AuthorizeTarget,
    ListAccess,
    ObjectTarget,
    OwnedTarget,
    PageRow,
    ProjectTarget,
    Target,
    user_abilities,
)
from codemie_acs.service.errors import AcsError, AcsNotFoundError
from codemie_acs.service.parameters import merge_parameters
from codemie_acs.service import registry
from codemie_acs.service.registry.entries import OperationKey, SystemAuthorityEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.system_context import system_context
from codemie_acs.vocabulary import FieldAccess, ObjectType, Verb
from tests.codemie_acs.capture import Logged, set_mode
from tests.codemie_acs.legacy_rows import save_assistant, save_conversation
from tests.codemie_acs.login import load_user
from tests.codemie_acs.owned_classes import (
    GOVERNED_HOST_OPERATION,
    OWNED_REGISTRY,
    PROJECT_HOST_OPERATION,
    assistant_user_mapping,
    declare_owned_classes,
    save_project_host_record,
)
from tests.codemie_acs.parity_cases import DETAIL_CASES
from tests.codemie_acs.seed import ALPHA, seed

SITE = "/v1/assistants/id/{assistant_id}"
IMPLEMENTATIONS = [("legacy", LegacyAdapter)]
LOGIN_CASES = [case for case in DETAIL_CASES if case.via_login]
BEDROCK = (
    '{"bedrock_agent_id": "a", "bedrock_agent_alias_id": "b", "bedrock_agent_name": "n", '
    '"bedrock_agent_version": "1", "bedrock_aws_settings_id": "s"}'
)


@pytest.fixture
def seeded(sync_engine):
    return seed(sync_engine)


def _login_user(seeded, key: str) -> User:
    seed_user = seeded.users[key]
    return User(
        id=seed_user.id,
        username=seed_user.username,
        name=seed_user.username,
        email=seed_user.email,
        project_names=list(seed_user.projects),
    )


def _check(user: User, assistant_id: str):
    return facade.check(
        make_context(user, "corr"), "assistant.read", Target("assistant", assistant_id), SITE, model=Assistant
    )


@pytest.mark.parametrize(("mode", "implementation"), IMPLEMENTATIONS)
@pytest.mark.parametrize("case", LOGIN_CASES, ids=[case.id for case in LOGIN_CASES])
def test_detail_case_gives_the_verdict_and_abilities_of_today(mode, implementation, case, seeded):
    user = _login_user(seeded, case.user)

    decision = _check(user, seeded.assistant_id(case.assistant))

    assert isinstance(facade.implementation(AcsMode(mode)), implementation)
    assert decision.found is True
    assert decision.allowed is case.verdict
    assert user_abilities(decision) == case.user_abilities
    assert decision.object.id == seeded.assistant_id(case.assistant)


def test_remote_entity_assistant_has_no_edit_like_today(seeded, sync_engine):
    with sync_engine.begin() as conn:
        conn.execute(
            text("UPDATE assistants SET bedrock = CAST(:b AS jsonb) WHERE id = :id"),
            {"b": BEDROCK, "id": seeded.assistant_id("P")},
        )
    owner = load_user(seeded.users["O"])

    decision = _check(owner, seeded.assistant_id("P"))

    today = [action.value for action in Ability(owner).list(Assistant.find_by_id(seeded.assistant_id("P")))]
    assert Verb.EDIT not in decision.verbs
    assert decision.allowed is True
    assert user_abilities(decision) == today
    assert "write" not in today


def test_adapter_looks_up_once_through_the_given_model(seeded):
    looked_up: list[str] = []

    class RecordingModel:
        find_by_id = staticmethod(lambda object_id: looked_up.append(object_id) or Assistant.find_by_id(object_id))
        lookup_select = Assistant.lookup_select
        lookup_row = Assistant.lookup_row

    context = make_context(load_user(seeded.users["O"]), "corr")
    target = Target("assistant", seeded.assistant_id("P"))

    decision = LegacyAdapter().check_object(context, "assistant.read", target, RecordingModel)

    assert looked_up == [seeded.assistant_id("P")]
    assert decision.object.id == seeded.assistant_id("P")


def test_legacy_verbs_map_today_s_actions(seeded):
    assistant = Assistant.find_by_id(seeded.assistant_id("P"))

    owner_verbs = legacy_verbs(load_user(seeded.users["O"]), assistant)
    grantee_verbs = legacy_verbs(load_user(seeded.users["G"]), assistant)
    stranger_verbs = legacy_verbs(load_user(seeded.users["X"]), assistant)

    assert owner_verbs == frozenset(Verb)
    assert grantee_verbs == frozenset({Verb.VIEW, Verb.USE})
    assert stranger_verbs == frozenset()


PLATFORM_OPERATION = "data-source.import"
PLATFORM_PERMISSION = "data-source:import"
PROJECT_OPERATION = "assistant.create"
OWNED_OPERATION = GOVERNED_HOST_OPERATION
GATE_SITE = "/v1/gate"
PROJECT = "alpha"
RECORD_ID = "mapping-1"
MISSING_RECORD_ID = "no-such-mapping"
STANDARD_NOT_FOUND = (404, "Not found", None, None)


class RecordingEntry:
    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.calls: list[tuple[User, Any]] = []

    def __call__(self, user: User, target: Any) -> bool:
        self.calls.append((user, target))
        return self.answer


class MappingRecord:
    __table__ = assistant_user_mapping
    loaded: list[str] = []
    records: dict[str, object] = {RECORD_ID: object()}

    @classmethod
    def find_by_id(cls, record_id: str):
        cls.loaded.append(record_id)
        return cls.records.get(record_id)


class LookuplessRecord:
    __table__ = assistant_user_mapping


@pytest.fixture
def register_checks(sync_engine, monkeypatch) -> Callable[[dict[str, Callable[[User, Any], bool]]], None]:
    set_mode(sync_engine, AcsMode.LEGACY)
    declare_owned_classes(monkeypatch)
    monkeypatch.setattr(MappingRecord, "loaded", [])

    def register(checks: dict[str, Callable[[User, Any], bool]]) -> None:
        monkeypatch.setitem(facade._implementations, AcsMode.LEGACY, LegacyAdapter(checks, checks))

    return register


def _caller() -> User:
    return User(id="caller", username="caller", name="caller")


def _context():
    return make_context(_caller(), "corr")


def _check_failures(records: list[Logged]) -> list[Logged]:
    return [record for record in records if record.message.startswith("acs_check_failed:")]


def _gate_call():
    return facade.gate_decision(_context(), PLATFORM_PERMISSION, GATE_SITE)


def _no_target_call():
    return authorize(_context(), PLATFORM_OPERATION, None, refuse=False)


def _project_call():
    return authorize(_context(), PROJECT_OPERATION, ProjectTarget(PROJECT), refuse=False)


def _owned_call():
    return authorize(_context(), OWNED_OPERATION, OwnedTarget(MappingRecord, RECORD_ID), refuse=False)


@pytest.mark.parametrize(
    ("user_key", "verbs", "allowed"),
    [
        ("O", frozenset(Verb), True),
        ("G", frozenset({Verb.VIEW, Verb.USE}), True),
        ("X", frozenset(), False),
    ],
    ids=["owner", "grantee", "stranger"],
)
def test_an_object_target_gives_the_verdict_of_ability(register_checks, seeded, user_key, verbs, allowed):
    register_checks({})
    user = load_user(seeded.users[user_key])
    target = ObjectTarget(Assistant, seeded.assistant_id("P"))

    decision = authorize(make_context(user, "corr"), "assistant.read", target, refuse=False)

    assert (decision.verbs, decision.allowed) == (verbs, allowed)


GUARDRAIL_OWNER = "guardrail-owner"
GUARDRAIL_SUBJECTS = {
    "owner": User(id=GUARDRAIL_OWNER, username="owner", name="owner"),
    "holder of the host verb": User(
        id="project-admin", username="pa", name="pa", project_names=[PROJECT], admin_project_names=[PROJECT]
    ),
    "holder of the any permission": User(id="platform-admin", username="adm", name="adm", is_admin=True),
    "project member": User(id="member", username="member", name="member", project_names=[PROJECT]),
}


def _write_check_of_today(user: User, guardrail: Guardrail) -> bool:
    return Ability(user).can(Action.WRITE, guardrail)


@pytest.mark.parametrize(
    ("subject", "allowed"),
    [
        ("owner", True),
        ("holder of the host verb", True),
        ("holder of the any permission", True),
        ("project member", False),
    ],
)
def test_an_owned_record_of_a_declared_class_gives_the_check_of_today_on_its_row(register_checks, subject, allowed):
    register_checks({PROJECT_HOST_OPERATION: _write_check_of_today})
    record_id = save_project_host_record(GUARDRAIL_OWNER, PROJECT)
    context = make_context(GUARDRAIL_SUBJECTS[subject], "corr")

    decision = authorize(context, PROJECT_HOST_OPERATION, OwnedTarget(Guardrail, record_id), refuse=False)

    assert (decision.found, decision.has_path, decision.allowed) == (True, allowed, allowed)


@pytest.mark.parametrize("answer", [True, False], ids=["yes", "no"])
def test_a_gate_and_an_authorize_with_no_target_share_one_entry_and_pass_it_the_user_and_no_target(
    register_checks, answer
):
    entry = RecordingEntry(answer)
    register_checks({PLATFORM_OPERATION: entry})

    gate = _gate_call()
    no_target = _no_target_call()

    assert (gate.allowed, no_target.allowed) == (answer, answer)
    assert [(user.id, target) for user, target in entry.calls] == [("caller", None), ("caller", None)]


@pytest.mark.parametrize("answer", [True, False], ids=["yes", "no"])
def test_a_project_target_passes_the_project_name_to_the_entry(register_checks, answer):
    entry = RecordingEntry(answer)
    register_checks({PROJECT_OPERATION: entry})

    decision = _project_call()

    assert decision.allowed is answer
    assert [(user.id, target) for user, target in entry.calls] == [("caller", PROJECT)]


@pytest.mark.parametrize("answer", [True, False], ids=["yes", "no"])
def test_an_owned_record_target_loads_the_record_once_and_passes_it_to_the_entry(register_checks, answer):
    entry = RecordingEntry(answer)
    register_checks({OWNED_OPERATION: entry})

    decision = _owned_call()

    assert (decision.found, decision.allowed) == (True, answer)
    assert MappingRecord.loaded == [RECORD_ID]
    assert entry.calls == [(entry.calls[0][0], MappingRecord.records[RECORD_ID])]
    assert entry.calls[0][0].id == "caller"


def test_a_missing_owned_record_is_not_found_and_the_entry_is_not_asked(register_checks):
    entry = RecordingEntry(True)
    register_checks({OWNED_OPERATION: entry})

    decision = authorize(_context(), OWNED_OPERATION, OwnedTarget(MappingRecord, MISSING_RECORD_ID), refuse=False)

    assert (decision.found, decision.allowed) == (False, False)
    assert entry.calls == []


NO_ENTRY_CALLS = {
    "gate": (f"{GATE_SITE},", _gate_call),
    "no target": (f"authorize {PLATFORM_OPERATION} at {__name__}:", _no_target_call),
    "project target": (f"authorize {PROJECT_OPERATION} at {__name__}:", _project_call),
    "owned record": (f"authorize {OWNED_OPERATION} at {__name__}:", _owned_call),
}


@pytest.mark.parametrize("call", sorted(NO_ENTRY_CALLS))
def test_an_operation_with_no_entry_is_the_acs_500_with_one_log_line(register_checks, captured_logs, call):
    register_checks({})
    site, run = NO_ENTRY_CALLS[call]

    with pytest.raises(AcsError) as caught:
        run()

    assert (caught.value.code, caught.value.message) == (500, "Access check failed")
    failures = _check_failures(captured_logs)
    assert len(failures) == 1
    assert f"site={site}" in failures[0].message


def test_an_owned_record_model_with_no_record_lookup_is_the_acs_500_with_one_log_line(register_checks, captured_logs):
    entry = RecordingEntry(True)
    register_checks({OWNED_OPERATION: entry})

    with pytest.raises(AcsError) as caught:
        authorize(_context(), OWNED_OPERATION, OwnedTarget(LookuplessRecord, RECORD_ID), refuse=False)

    assert (caught.value.code, caught.value.message) == (500, "Access check failed")
    failures = _check_failures(captured_logs)
    assert len(failures) == 1
    assert f"site=authorize {OWNED_OPERATION} at {__name__}:" in failures[0].message
    assert entry.calls == []


def _no_target() -> AuthorizeTarget:
    return None


REFUSED_TARGETS = {
    "no target": (PLATFORM_OPERATION, _no_target),
    "project target": (PROJECT_OPERATION, lambda: ProjectTarget(PROJECT)),
    "owned record": (OWNED_OPERATION, lambda: OwnedTarget(MappingRecord, RECORD_ID)),
}


class _Refused(Exception):
    pass


def _raises_refused_denied():
    raise _Refused("denied")


def _raises_refused_not_found(object_id: str):
    raise _Refused(f"not found {object_id}")


@pytest.mark.parametrize("name", ["no target", "project target"])
def test_a_refused_call_raises_the_passed_denied(register_checks, name):
    operation, target = REFUSED_TARGETS[name]
    register_checks({operation: RecordingEntry(False)})

    with pytest.raises(_Refused, match="^denied$"):
        authorize(_context(), operation, target(), denied=_raises_refused_denied)


def test_an_owned_record_refused_with_both_refusals_raises_the_passed_denied(register_checks):
    register_checks({OWNED_OPERATION: RecordingEntry(False)})

    with pytest.raises(_Refused, match="^denied$"):
        authorize(
            _context(),
            OWNED_OPERATION,
            OwnedTarget(MappingRecord, RECORD_ID),
            not_found=_raises_refused_not_found,
            denied=_raises_refused_denied,
        )


def test_a_missing_owned_record_raises_the_passed_not_found(register_checks):
    register_checks({OWNED_OPERATION: RecordingEntry(True)})

    with pytest.raises(_Refused, match=f"^not found {MISSING_RECORD_ID}$"):
        authorize(
            _context(),
            OWNED_OPERATION,
            OwnedTarget(MappingRecord, MISSING_RECORD_ID),
            not_found=_raises_refused_not_found,
        )


@pytest.mark.parametrize("name", ["no target", "project target"])
def test_a_refused_call_with_no_denied_is_the_403_access_denied(register_checks, name):
    operation, target = REFUSED_TARGETS[name]
    register_checks({operation: RecordingEntry(False)})

    with pytest.raises(AcsDenialError) as caught:
        authorize(_context(), operation, target())

    assert (caught.value.code, caught.value.details) == (403, {"acs_code": "access_denied"})


@pytest.mark.parametrize("denied", [None, _raises_refused_denied], ids=["no denied", "denied"])
def test_an_owned_record_refused_with_no_not_found_is_the_standard_404(register_checks, denied):
    register_checks({OWNED_OPERATION: RecordingEntry(False)})

    with pytest.raises(AcsNotFoundError) as caught:
        authorize(_context(), OWNED_OPERATION, OwnedTarget(MappingRecord, RECORD_ID), denied=denied)

    assert (caught.value.code, caught.value.message, caught.value.details, caught.value.help) == STANDARD_NOT_FOUND


def test_an_object_with_no_verb_refused_with_no_not_found_is_the_standard_404(register_checks, seeded):
    register_checks({})
    stranger = load_user(seeded.users["X"])
    target = ObjectTarget(Assistant, seeded.assistant_id("P"))

    with pytest.raises(AcsNotFoundError) as caught:
        authorize(make_context(stranger, "corr"), "assistant.read", target)

    assert (caught.value.code, caught.value.message, caught.value.details, caught.value.help) == STANDARD_NOT_FOUND


def test_a_missing_owned_record_with_no_not_found_is_the_standard_404(register_checks):
    register_checks({OWNED_OPERATION: RecordingEntry(True)})

    with pytest.raises(AcsNotFoundError) as caught:
        authorize(_context(), OWNED_OPERATION, OwnedTarget(MappingRecord, MISSING_RECORD_ID))

    assert (caught.value.code, caught.value.message, caught.value.details, caught.value.help) == STANDARD_NOT_FOUND


@pytest.mark.parametrize("answer", [True, False], ids=["yes", "no"])
def test_refuse_off_returns_the_entry_answer_without_raising(register_checks, answer):
    register_checks({PLATFORM_OPERATION: RecordingEntry(answer)})

    decision = authorize(_context(), PLATFORM_OPERATION, None, refuse=False)

    assert (decision.allowed, decision.mode) == (answer, AcsMode.LEGACY)


def test_a_subject_with_no_user_is_answered_before_the_legacy_entries(register_checks):
    entry = RecordingEntry(True)
    register_checks({PLATFORM_OPERATION: entry, PROJECT_OPERATION: entry, OWNED_OPERATION: entry})
    assistant_id = save_assistant().id
    anonymous = make_anonymous_context("corr", stream=False)

    no_target = authorize(anonymous, PLATFORM_OPERATION, None, refuse=False)
    project = authorize(anonymous, PROJECT_OPERATION, ProjectTarget(PROJECT), refuse=False)
    owned = authorize(anonymous, OWNED_OPERATION, OwnedTarget(MappingRecord, RECORD_ID), refuse=False)
    on_object = authorize(anonymous, "assistant.read", ObjectTarget(Assistant, assistant_id), refuse=False)

    assert (no_target.allowed, project.allowed) == (False, False)
    assert (owned.found, owned.has_path, owned.allowed) == (True, False, False)
    assert (on_object.found, on_object.verbs, on_object.allowed) == (True, frozenset(), False)
    assert entry.calls == []
    assert MappingRecord.loaded == [RECORD_ID]


LABEL_MODULE = "tests/codemie_acs/test_legacy_adapter.py"
KEYED_LABEL = "legacy-keyed-label"
SEVERAL_TYPES_OPERATION = "access-list.read"


def test_a_system_label_is_matched_by_the_operation_and_its_type(register_checks, monkeypatch):
    entry = RecordingEntry(False)
    register_checks({PLATFORM_OPERATION: entry, OWNED_OPERATION: entry})
    listed = (
        OperationKey(PLATFORM_OPERATION, None),
        OperationKey(OWNED_OPERATION, ObjectType.ASSISTANT),
        OperationKey(SEVERAL_TYPES_OPERATION, ObjectType.ASSISTANT),
    )
    label = SystemAuthorityEntry(KEYED_LABEL, (LABEL_MODULE,), listed)
    monkeypatch.setattr(registry, "SHIPPED_REGISTRY", replace(OWNED_REGISTRY, system_authorities=(label,)))
    assistant = ObjectTarget(Assistant, save_assistant().id)
    conversation = ObjectTarget(Conversation, save_conversation().id)

    with system_context(KEYED_LABEL) as context:
        no_target = authorize(context, PLATFORM_OPERATION, None, refuse=False)
        owned = authorize(context, OWNED_OPERATION, OwnedTarget(MappingRecord, RECORD_ID), refuse=False)
        listed_type = authorize(context, SEVERAL_TYPES_OPERATION, assistant, refuse=False)
        other_type = authorize(context, SEVERAL_TYPES_OPERATION, conversation, refuse=False)

    assert no_target.allowed is True
    assert (owned.found, owned.has_path, owned.allowed) == (True, False, True)
    assert (listed_type.found, listed_type.allowed) == (True, True)
    assert (other_type.found, other_type.allowed) == (True, False)
    assert entry.calls == []


def test_a_system_label_is_refused_an_operation_only_another_label_lists(monkeypatch):
    label = SystemAuthorityEntry(KEYED_LABEL, (LABEL_MODULE,), (OperationKey(PLATFORM_OPERATION, None),))
    labelled = replace(SHIPPED_REGISTRY, system_authorities=(*SHIPPED_REGISTRY.system_authorities, label))
    monkeypatch.setattr(registry, "SHIPPED_REGISTRY", labelled)
    adapter = LegacyAdapter({}, {})

    with system_context(KEYED_LABEL) as keyed:
        listed = adapter.check_context(keyed, PLATFORM_OPERATION, None)
    with system_context(SHIPPED_REGISTRY.system_authorities[0].label) as other:
        unlisted = adapter.check_context(other, PLATFORM_OPERATION, None)

    assert (listed, unlisted) == (True, False)


LEGACY_CREATOR = User(id="legacy-creator", username="creator", name="creator", project_names=["nowhere"])
LEGACY_PROJECT_ADMIN = User(
    id="legacy-pa", username="pa", name="pa", project_names=["nowhere"], admin_project_names=["legacy-project"]
)
LEGACY_MEMBER = User(id="legacy-member", username="member", name="member", project_names=["legacy-project"])
LEGACY_STRANGER = User(id="legacy-stranger", username="stranger", name="stranger", project_names=["nowhere"])
EVERY_VERB = frozenset({Verb.VIEW, Verb.USE, Verb.EDIT, Verb.MANAGE})


@pytest.mark.parametrize(
    ("user", "abilities", "verbs", "operations", "system_prompt"),
    [
        pytest.param(
            LEGACY_CREATOR,
            ["read", "write", "delete"],
            EVERY_VERB,
            {"assistant.read": True, "assistant.update": True, "assistant.delete": True},
            FieldAccess.EDITABLE,
            id="creator",
        ),
        pytest.param(
            LEGACY_PROJECT_ADMIN,
            ["read", "write", "delete"],
            EVERY_VERB,
            {"assistant.read": True, "assistant.update": True, "assistant.delete": True},
            FieldAccess.EDITABLE,
            id="project admin",
        ),
        pytest.param(
            LEGACY_MEMBER,
            ["read"],
            frozenset({Verb.VIEW, Verb.USE}),
            {"assistant.read": True, "assistant.update": False, "assistant.delete": False},
            FieldAccess.HIDDEN,
            id="member",
        ),
        pytest.param(
            LEGACY_STRANGER,
            [],
            frozenset(),
            {"assistant.read": False, "assistant.update": False, "assistant.delete": False},
            FieldAccess.HIDDEN,
            id="stranger",
        ),
    ],
)
def test_the_legacy_page_reader_gives_the_values_of_the_legacy_verdict_of_a_saved_assistant(
    user, abilities, verbs, operations, system_prompt
):
    created_by = CreatedByUser(id=LEGACY_CREATOR.id, username="creator", name="creator")
    saved = save_assistant(project="legacy-project", shared=True, created_by=created_by)
    reader = LegacyAdapter().list_access(make_context(user, "corr"), ObjectType.ASSISTANT, "assistant.list", Assistant)
    rows = [PageRow(item=saved)]

    [values] = reader.page_reader.verbs(rows)

    assert reader.page_reader.user_abilities(rows) == [abilities]
    assert values.verbs == verbs
    assert {name: values.operations[name] for name in operations} == operations
    assert values.fields["system_prompt"] == system_prompt
    assert (values.publish_missing, values.edit_locked) == ([], False)


def _raw_ids(sync_engine, condition: str, params) -> set[str]:
    query = text(f"SELECT acs_page.id FROM assistants AS acs_page WHERE {condition}")
    with sync_engine.connect() as connection:
        return {str(row) for row in connection.execute(query, params).scalars()}


def _orm_ids(sync_engine, condition) -> set[str]:
    with sync_engine.connect() as connection:
        return {str(row) for row in connection.execute(select(Assistant.id).where(condition)).scalars()}


def _legacy_text(user: User):
    return LegacyAdapter().list_text(make_context(user, "corr"), ObjectType.ASSISTANT, "assistant.list", Assistant)


def test_the_legacy_raw_text_gives_the_filter_path_term_and_marketplace_limit_rows_of_the_legacy_access(
    seeded, sync_engine, monkeypatch
):
    monkeypatch.setattr(config, "EXTERNAL_USER_ALLOWED_PROJECTS", [ALPHA])
    external = User(id="external", username="external", name="external", user_type=config.EXTERNAL_USER_TYPE)
    users = {key: load_user(seeded.users[key]) for key in ("G", "M", "X")} | {"external": external}

    for label, user in users.items():
        raw = _legacy_text(user)
        access = default_list_access(user)
        for raw_term, term in (
            (raw.filter, or_(*access.arms)),
            (raw.path_term, access.path_term),
            (raw.marketplace_limit, access.marketplace_limit),
        ):
            assert _raw_ids(sync_engine, raw_term, raw.params) == _orm_ids(sync_engine, term), label
    assert _raw_ids(sync_engine, _legacy_text(users["G"]).path_term, _legacy_text(users["G"]).params)
    assert _raw_ids(sync_engine, _legacy_text(external).marketplace_limit, _legacy_text(external).params)


def test_the_legacy_raw_parameters_have_acs_names_that_merge_with_the_names_of_a_caller():
    raw = _legacy_text(LEGACY_MEMBER)
    _, caller = relation.named_text(select(Assistant.id).where(Assistant.creator == "someone", Assistant.shared))

    merged = merge_parameters(raw.params, caller)

    assert all(name.startswith("acs_") for name in raw.params)
    assert set(merged) == set(raw.params) | set(caller)


def test_the_legacy_raw_text_is_built_from_the_legacy_list_access_of_the_type(monkeypatch):
    def only_named(user: User) -> ListAccess:
        return replace(default_list_access(user), arms=(Assistant.name == "only-this",))

    monkeypatch.setattr(legacy_adapter, "LIST_ACCESS", {ObjectType.ASSISTANT: only_named})

    raw = _legacy_text(LEGACY_MEMBER)

    assert raw.filter == "(acs_page.name = :acs_filter_1)"
    assert raw.params["acs_filter_1"] == "only-this"
    assert raw.page_reader is not None
