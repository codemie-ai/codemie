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

from typing import NoReturn
from unittest.mock import patch

import pytest
from fastapi import Depends, FastAPI, status
from fastapi.testclient import TestClient
from sqlalchemy import column, table

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import extended_http_exception_handler
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.api import AcsMode, Authorized, ObjectTarget, OwnedTarget, authorize
from codemie_acs.service.context import get_request_context
from codemie_acs.service.decision import OwnedVerdict
from codemie_acs.service.errors import AcsError, NoCheckError
from codemie_acs.service.registry.entries import GovernedHost, OwnedClassEntry
from codemie_acs.testing import acs_seam, authenticate_as
from codemie_acs.vocabulary import ObjectType, Verb

ASSISTANT_ID = "assistant-123"
READ_OPERATION = "assistant.read"
USE_OPERATION = "assistant.use"
EDIT_OPERATION = "assistant.update"
PERSONAL_OPERATION = "personal-integration.delete"
HOST_DENIED_STATUS = status.HTTP_418_IM_A_TEAPOT
HOST_NOT_FOUND_MESSAGE = "Host not found"
STANDARD_NOT_FOUND_BODY = {"error": {"message": "Not found", "details": None, "help": None}}
ACS_DENIED_DETAILS = {"acs_code": "access_denied"}
PASSIVE_AND_ACTIVATED = [AcsMode.LEGACY, AcsMode.ENFORCE]
ALL_VERBS = frozenset(Verb)
PRESENT_RECORD = "present"
MISSING_RECORD = "missing"


def _user() -> User:
    return User(id="reader-1", username="reader", name="Reader")


def _assistant() -> Assistant:
    return Assistant(
        id=ASSISTANT_ID,
        name="Test Assistant",
        description="Test Description",
        project="demo",
        system_prompt="Test Prompt",
        slug="test-assistant",
    )


def _host_not_found(object_id: str) -> NoReturn:
    raise ExtendedHTTPException(code=status.HTTP_404_NOT_FOUND, message=HOST_NOT_FOUND_MESSAGE, details=object_id)


def _host_denied() -> NoReturn:
    raise ExtendedHTTPException(code=HOST_DENIED_STATUS, message="Host denial", details="host text")


@pytest.fixture
def stored():
    with patch.object(Assistant, "find_by_id", return_value=_assistant()) as find_by_id:
        yield find_by_id


@pytest.fixture
def missing():
    with patch.object(Assistant, "find_by_id", return_value=None) as find_by_id:
        yield find_by_id


def _decide(seam, operation, *, refuse=True, not_found=None, denied=None):
    if not refuse:
        return authorize(seam.context(_user()), operation, ObjectTarget(Assistant, ASSISTANT_ID), refuse=False)
    return authorize(
        seam.context(_user()),
        operation,
        ObjectTarget(Assistant, ASSISTANT_ID),
        not_found=not_found,
        denied=denied,
    )


def _refusal(seam, operation, **refusals) -> ExtendedHTTPException:
    with pytest.raises(ExtendedHTTPException) as caught:
        _decide(seam, operation, **refusals)
    return caught.value


def _assert_standard_not_found(refusal: ExtendedHTTPException) -> None:
    assert refusal.code == status.HTTP_404_NOT_FOUND
    assert refusal.message == "Not found"
    assert refusal.details is None
    assert refusal.help is None


def _assert_acs_denied(refusal: ExtendedHTTPException) -> None:
    assert refusal.code == status.HTTP_403_FORBIDDEN
    assert refusal.details == ACS_DENIED_DETAILS


def _assert_host_not_found(refusal: ExtendedHTTPException) -> None:
    assert refusal.code == status.HTTP_404_NOT_FOUND
    assert refusal.message == HOST_NOT_FOUND_MESSAGE
    assert refusal.details == ASSISTANT_ID


ALLOWING_CASES = {
    "verbs unset": ({}, EDIT_OPERATION),
    "use verb": ({"verbs": {"use"}}, USE_OPERATION),
    "view verb": ({"verbs": {"view"}}, READ_OPERATION),
}


@pytest.mark.parametrize("case", sorted(ALLOWING_CASES))
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_object_authorize_that_the_verbs_allow_returns_an_allowed_decision(stored, mode, case):
    seam_arguments, operation = ALLOWING_CASES[case]

    with acs_seam(mode=mode, **seam_arguments) as active:
        decision = _decide(active, operation, not_found=_host_not_found, denied=_host_denied)

    assert decision.allowed is True
    assert decision.found is True


def test_object_authorize_in_enforce_with_a_false_verdict_raises_the_standard_not_found_without_an_acs_code(stored):
    with acs_seam(verdict=False, mode=AcsMode.ENFORCE) as active:
        refusal = _refusal(active, READ_OPERATION)

    _assert_standard_not_found(refusal)


@pytest.mark.parametrize(
    "refusals", [{}, {"not_found": _host_not_found, "denied": _host_denied}], ids=["bare", "sited"]
)
def test_object_authorize_in_enforce_with_a_view_verb_on_an_edit_operation_raises_the_acs_403(stored, refusals):
    with acs_seam(verbs={"view"}, mode=AcsMode.ENFORCE) as active:
        refusal = _refusal(active, EDIT_OPERATION, **refusals)

    _assert_acs_denied(refusal)


def test_object_authorize_in_legacy_with_a_view_verb_on_an_edit_operation_raises_the_site_denial(stored):
    with acs_seam(verbs={"view"}, mode=AcsMode.LEGACY) as active:
        refusal = _refusal(active, EDIT_OPERATION, not_found=_host_not_found, denied=_host_denied)

    assert refusal.code == HOST_DENIED_STATUS


def test_object_authorize_in_legacy_with_a_view_verb_on_an_edit_operation_raises_the_default_403(stored):
    with acs_seam(verbs={"view"}, mode=AcsMode.LEGACY) as active:
        refusal = _refusal(active, EDIT_OPERATION, not_found=_host_not_found)

    _assert_acs_denied(refusal)


def test_object_authorize_in_legacy_with_a_false_verdict_and_an_existing_record_raises_the_site_denial(stored):
    with acs_seam(verdict=False, mode=AcsMode.LEGACY) as active:
        refusal = _refusal(active, READ_OPERATION, not_found=_host_not_found, denied=_host_denied)

    assert refusal.code == HOST_DENIED_STATUS


def test_object_authorize_in_legacy_with_a_false_verdict_and_a_missing_record_raises_the_site_not_found(missing):
    with acs_seam(verdict=False, mode=AcsMode.LEGACY) as active:
        refusal = _refusal(active, READ_OPERATION, not_found=_host_not_found, denied=_host_denied)

    _assert_host_not_found(refusal)


@pytest.mark.parametrize("record", ["stored", "missing"])
def test_object_authorize_in_legacy_with_a_false_verdict_and_no_refusals_raises_the_standard_not_found(request, record):
    request.getfixturevalue(record)

    with acs_seam(verdict=False, mode=AcsMode.LEGACY) as active:
        refusal = _refusal(active, READ_OPERATION)

    _assert_standard_not_found(refusal)


@pytest.mark.parametrize("record", ["stored", "missing"])
def test_object_authorize_in_enforce_with_a_false_verdict_and_refusals_raises_the_site_not_found(request, record):
    request.getfixturevalue(record)

    with acs_seam(verdict=False, mode=AcsMode.ENFORCE) as active:
        refusal = _refusal(active, READ_OPERATION, not_found=_host_not_found, denied=_host_denied)

    _assert_host_not_found(refusal)


@pytest.mark.parametrize("refusals", [{}, {"not_found": _host_not_found}], ids=["bare", "sited"])
def test_object_authorize_in_enforce_with_a_missing_record_raises_not_found(missing, refusals):
    with acs_seam(mode=AcsMode.ENFORCE) as active:
        refusal = _refusal(active, READ_OPERATION, **refusals)

    if refusals:
        _assert_host_not_found(refusal)
    else:
        _assert_standard_not_found(refusal)


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_object_authorize_verbs_decide_when_a_verdict_is_given_too(stored, mode):
    with acs_seam(verdict=False, verbs={"view"}, mode=mode) as active:
        allowed = _decide(active, READ_OPERATION, refuse=False)
        refused = _decide(active, EDIT_OPERATION, refuse=False)

    assert allowed.allowed is True
    assert refused.allowed is False


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_object_authorize_without_refusal_returns_the_seam_decision(stored, mode):
    with acs_seam(verbs={"view", "use"}, mode=mode) as active:
        allowed = _decide(active, USE_OPERATION, refuse=False)
        refused = _decide(active, EDIT_OPERATION, refuse=False)

    assert (allowed.allowed, allowed.found, allowed.verbs, allowed.mode) == (
        True,
        True,
        frozenset({Verb.VIEW, Verb.USE}),
        mode,
    )
    assert (refused.allowed, refused.found, refused.verbs, refused.mode) == (
        False,
        True,
        frozenset({Verb.VIEW, Verb.USE}),
        mode,
    )


DECISION_OBJECTS = {
    "legacy denial": (AcsMode.LEGACY, EDIT_OPERATION, True),
    "legacy allow": (AcsMode.LEGACY, READ_OPERATION, True),
    "enforce denial": (AcsMode.ENFORCE, EDIT_OPERATION, False),
    "enforce allow": (AcsMode.ENFORCE, READ_OPERATION, True),
}


@pytest.mark.parametrize("case", sorted(DECISION_OBJECTS))
def test_object_decision_without_refusal_drops_the_record_of_a_denial_in_enforce_only(stored, case):
    mode, operation, carries_the_record = DECISION_OBJECTS[case]

    with acs_seam(verbs={"view"}, mode=mode) as active:
        decision = _decide(active, operation, refuse=False)

    assert (decision.object is not None) is carries_the_record


SEAM_VERBS = {
    "all verbs": ({}, ALL_VERBS),
    "false verdict": ({"verdict": False}, frozenset()),
    "no implication": ({"verbs": {"view", "use"}}, frozenset({Verb.VIEW, Verb.USE})),
}


@pytest.mark.parametrize("case", sorted(SEAM_VERBS))
def test_object_decision_carries_the_seam_verbs(stored, case):
    seam_arguments, expected = SEAM_VERBS[case]

    with acs_seam(**seam_arguments) as active:
        decision = _decide(active, READ_OPERATION, refuse=False)

    assert decision.verbs == expected


def test_object_authorize_of_a_missing_record_without_refusal_returns_not_found(missing):
    with acs_seam(mode=AcsMode.ENFORCE) as active:
        decision = _decide(active, READ_OPERATION, refuse=False)

    assert (decision.allowed, decision.found, decision.verbs) == (False, False, frozenset())


def test_object_authorize_in_legacy_with_a_refusal_argument_and_refuse_off_is_the_acs_500(stored):
    with acs_seam(mode=AcsMode.LEGACY) as active, pytest.raises(AcsError) as caught:
        authorize(
            active.context(_user()),
            READ_OPERATION,
            ObjectTarget(Assistant, ASSISTANT_ID),
            not_found=_host_not_found,
            refuse=False,
        )

    assert caught.value.code == status.HTTP_500_INTERNAL_SERVER_ERROR


def test_object_authorize_without_a_context_is_the_acs_500(stored):
    with acs_seam(), pytest.raises(AcsError) as caught:
        authorize(None, READ_OPERATION, ObjectTarget(Assistant, ASSISTANT_ID), refuse=False)

    assert caught.value.code == status.HTTP_500_INTERNAL_SERVER_ERROR


def test_shadow_answers_a_refusal_as_legacy_and_activating_answers_it_as_enforce(stored):
    with acs_seam(verbs={"view"}, mode=AcsMode.SHADOW) as active:
        shadow = _refusal(active, EDIT_OPERATION, not_found=_host_not_found, denied=_host_denied)
    with acs_seam(verbs={"view"}, mode=AcsMode.ACTIVATING) as active:
        activating = _refusal(active, EDIT_OPERATION, not_found=_host_not_found, denied=_host_denied)

    assert shadow.code == HOST_DENIED_STATUS
    _assert_acs_denied(activating)


def _authorize_app(operation: str, user: User | None = None) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    bootstrap.install(app)

    @app.get("/assistants/{assistant_id}/check")
    def check(assistant_id: str, _user: User = Depends(authenticate)) -> dict:
        decision = authorize(get_request_context(), operation, ObjectTarget(Assistant, assistant_id))
        return {"allowed": decision.allowed}

    app.dependency_overrides[authenticate] = authenticate_as(user or _user())
    return TestClient(app)


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_a_route_with_a_missing_record_and_no_refusals_answers_the_standard_404_body(missing, mode):
    with acs_seam(mode=mode):
        response = _authorize_app(READ_OPERATION).get(f"/assistants/{ASSISTANT_ID}/check")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == STANDARD_NOT_FOUND_BODY


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_a_route_with_a_false_verdict_and_no_refusals_answers_the_standard_404_body(stored, mode):
    with acs_seam(verdict=False, mode=mode):
        response = _authorize_app(READ_OPERATION).get(f"/assistants/{ASSISTANT_ID}/check")

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == STANDARD_NOT_FOUND_BODY


def test_a_route_in_enforce_with_only_the_use_verb_passes_a_use_operation(stored):
    with acs_seam(verbs={"use"}, mode=AcsMode.ENFORCE):
        response = _authorize_app(USE_OPERATION).get(f"/assistants/{ASSISTANT_ID}/check")

    assert response.status_code == status.HTTP_200_OK
    assert response.json() == {"allowed": True}


def _authorized_client(denied) -> TestClient:
    app = FastAPI()
    app.add_exception_handler(ExtendedHTTPException, extended_http_exception_handler)
    bootstrap.install(app)
    form = Authorized(Assistant, EDIT_OPERATION, _host_not_found, denied)

    @app.get("/assistants/{assistant_id}", dependencies=[Depends(form)])
    def read() -> dict:
        return {"ok": True}

    app.dependency_overrides[authenticate] = authenticate_as(_user())
    return TestClient(app)


@pytest.mark.parametrize("denied", [None, _host_denied], ids=["no-denied", "site-denied"])
def test_authorized_in_enforce_with_a_view_verb_on_an_edit_operation_answers_the_acs_403(stored, denied):
    with acs_seam(verbs={"view"}, mode=AcsMode.ENFORCE):
        response = _authorized_client(denied).get(f"/assistants/{ASSISTANT_ID}")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["details"] == ACS_DENIED_DETAILS


def test_authorized_in_legacy_with_a_view_verb_on_an_edit_operation_answers_the_site_denial(stored):
    with acs_seam(verbs={"view"}, mode=AcsMode.LEGACY):
        response = _authorized_client(_host_denied).get(f"/assistants/{ASSISTANT_ID}")

    assert response.status_code == HOST_DENIED_STATUS


def test_authorized_in_legacy_with_a_view_verb_and_no_denial_answers_the_default_403(stored):
    with acs_seam(verbs={"view"}, mode=AcsMode.LEGACY):
        response = _authorized_client(None).get(f"/assistants/{ASSISTANT_ID}")

    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert response.json()["error"]["details"] == ACS_DENIED_DETAILS


@pytest.mark.parametrize("denied", [None, _host_denied], ids=["no-denied", "site-denied"])
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_authorized_with_the_edit_verb_runs_the_route(stored, mode, denied):
    with acs_seam(verbs={"edit"}, mode=mode):
        response = _authorized_client(denied).get(f"/assistants/{ASSISTANT_ID}")

    assert response.status_code == status.HTTP_200_OK


class _Record:
    @staticmethod
    def find_by_id(record_id: str):
        return object() if record_id == PRESENT_RECORD else None


class _RecordWithoutLookup:
    pass


_RECORDS = table("records", column("id"), column("owner_id"), column("assistant_id"))
HOST_LESS_CLASS = OwnedClassEntry(
    table=_RECORDS,
    id_column=_RECORDS.c.id,
    owner=_RECORDS.c.owner_id,
    operations=(PERSONAL_OPERATION,),
)
ASSISTANT_HOSTED_CLASS = OwnedClassEntry(
    table=_RECORDS,
    id_column=_RECORDS.c.id,
    owner=_RECORDS.c.owner_id,
    operations=(PERSONAL_OPERATION, EDIT_OPERATION),
    host=GovernedHost(ObjectType.ASSISTANT, _RECORDS.c.assistant_id),
)


def _check_owned(seam, owned, operation, record_id=PRESENT_RECORD, model=_Record) -> OwnedVerdict:
    return seam.check_owned(seam.context(_user()), operation, OwnedTarget(model, record_id), owned)


OWNED_VERDICTS = {
    "all verbs": ({}, OwnedVerdict(True, True, True)),
    "no verbs": ({"verdict": False}, OwnedVerdict(True, False, False)),
    "one verb": ({"verbs": {"view"}}, OwnedVerdict(True, True, True)),
    "empty verbs": ({"verbs": set()}, OwnedVerdict(True, False, False)),
}


@pytest.mark.parametrize("case", sorted(OWNED_VERDICTS))
def test_owned_record_of_a_host_less_class_follows_whether_any_verb_is_held(case):
    seam_arguments, expected = OWNED_VERDICTS[case]

    with acs_seam(**seam_arguments) as active:
        verdict = _check_owned(active, HOST_LESS_CLASS, PERSONAL_OPERATION)

    assert verdict == expected


def test_owned_record_that_does_not_exist_is_not_found_with_no_path_and_not_allowed():
    with acs_seam() as active:
        verdict = _check_owned(active, HOST_LESS_CLASS, PERSONAL_OPERATION, MISSING_RECORD)

    assert verdict == OwnedVerdict(False, False, False)


def test_owned_record_of_a_model_without_a_lookup_has_no_seam_check():
    with acs_seam() as active, pytest.raises(NoCheckError):
        _check_owned(active, HOST_LESS_CLASS, PERSONAL_OPERATION, model=_RecordWithoutLookup)


HOSTED_VERDICTS = {
    "host verb held": ({"verbs": {"edit"}}, EDIT_OPERATION, OwnedVerdict(True, True, True)),
    "host verb not held": ({"verbs": {"view"}}, EDIT_OPERATION, OwnedVerdict(True, True, False)),
    "no verbs": ({"verdict": False}, EDIT_OPERATION, OwnedVerdict(True, False, False)),
    "operation without a host verb": ({"verbs": {"view"}}, PERSONAL_OPERATION, OwnedVerdict(True, True, True)),
}


@pytest.mark.parametrize("case", sorted(HOSTED_VERDICTS))
def test_owned_record_of_a_hosted_class_follows_the_verb_of_the_host_type(case):
    seam_arguments, operation, expected = HOSTED_VERDICTS[case]

    with acs_seam(**seam_arguments) as active:
        verdict = _check_owned(active, ASSISTANT_HOSTED_CLASS, operation)

    assert verdict == expected
