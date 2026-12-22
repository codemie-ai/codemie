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

from dataclasses import replace

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.routers.utils import raise_access_denied
from codemie_acs.service.codes import (
    ACCESS_DENIED_HELP,
    ACS_CODES,
    AcsCode,
    AcsDenialError,
    raise_acs_code,
    refuse,
)
from codemie_acs.service.decision import (
    ObjectDecision,
    ObjectTarget,
    OwnedTarget,
    ProjectTarget,
    TargetKind,
)
from codemie_acs.service.errors import AcsError, AcsNotFoundError
from codemie_acs.service.mode import AcsMode
from codemie_acs.vocabulary import Verb

OBJECT_ID = "assistant-1"
SITE = "/v1/assistants/id/{assistant_id}"
OBJECT_TARGET = ObjectTarget(model=object(), id=OBJECT_ID)
TARGETS = {
    TargetKind.OBJECT: OBJECT_TARGET,
    TargetKind.OWNED: OwnedTarget(model=dict, id=OBJECT_ID),
    TargetKind.PROJECT: ProjectTarget(OBJECT_ID),
    TargetKind.NONE: None,
}
NOT_FOUND = ObjectDecision(object=None, found=False, verbs=frozenset(), mode=AcsMode.LEGACY)
NO_VERB = ObjectDecision(object=None, found=True, verbs=frozenset(), mode=AcsMode.LEGACY)
USE_ONLY = ObjectDecision(object=None, found=True, verbs=frozenset({Verb.USE}), mode=AcsMode.LEGACY)
PASSIVE_MODES = [AcsMode.LEGACY, AcsMode.SHADOW]
ACTIVE_MODES = [AcsMode.ACTIVATING, AcsMode.ENFORCE]


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def not_found(self, object_id: str) -> None:
        self.calls.append(("not_found", object_id))

    def denied(self) -> None:
        self.calls.append(("denied",))


def _refuse(decision: ObjectDecision, mode: AcsMode) -> _Recorder:
    recorder = _Recorder()
    with pytest.raises(AcsError):
        refuse(replace(decision, mode=mode), OBJECT_TARGET, recorder.not_found, recorder.denied, site=SITE)
    return recorder


def test_the_codes_table_holds_every_code_with_its_status():
    assert dict(ACS_CODES) == {
        "access_denied": 403,
        "read_only_mode": 409,
        "stale_access_list": 409,
        "stale_history": 409,
        "turn_in_progress": 409,
        "guard_rejected": 403,
        "transfer_pinned": 409,
        "mode_changed": 409,
    }
    assert set(ACS_CODES) == set(AcsCode)


@pytest.mark.parametrize("code", list(AcsCode))
def test_a_denial_takes_its_status_from_the_table(code):
    with pytest.raises(AcsDenialError) as raised:
        raise_acs_code(code, "Refused", "Retry")

    assert raised.value.code == ACS_CODES[code]
    assert raised.value.details == {"acs_code": code.value}


def test_the_access_denied_help_is_the_help_of_the_host_denial():
    with pytest.raises(ExtendedHTTPException) as raised:
        raise_access_denied("view")

    assert raised.value.help == ACCESS_DENIED_HELP


@pytest.mark.parametrize("mode", [AcsMode.LEGACY, AcsMode.ENFORCE])
def test_refuse_answers_not_found_in_every_mode(mode):
    assert _refuse(NOT_FOUND, mode).calls == [("not_found", OBJECT_ID)]


@pytest.mark.parametrize("decision", [NO_VERB, USE_ONLY], ids=["no-verb", "use-only"])
@pytest.mark.parametrize("mode", PASSIVE_MODES)
def test_refuse_keeps_the_host_denial_in_legacy_and_shadow(mode, decision):
    assert _refuse(decision, mode).calls == [("denied",)]


@pytest.mark.parametrize("mode", ACTIVE_MODES)
def test_refuse_answers_no_verb_like_a_missing_id_in_activated_modes(mode):
    assert _refuse(NO_VERB, mode).calls == [("not_found", OBJECT_ID)]


@pytest.mark.parametrize("mode", ACTIVE_MODES)
def test_refuse_raises_access_denied_for_a_view_less_verb_in_activated_modes(mode):
    recorder = _Recorder()

    with pytest.raises(AcsDenialError) as raised:
        refuse(replace(USE_ONLY, mode=mode), OBJECT_TARGET, recorder.not_found, recorder.denied, site=SITE)

    assert raised.value.code == 403
    assert raised.value.details == {"acs_code": "access_denied"}
    assert recorder.calls == []


def _decision(mode, *, found=True, verbs=frozenset(), has_path=None):
    return ObjectDecision(object=None, found=found, verbs=verbs, mode=mode, has_path=has_path)


def _outcome(decision, kind, *, passed):
    recorder = _Recorder()
    arguments = (recorder.not_found, recorder.denied) if passed else (None, None)
    with pytest.raises(Exception) as raised:
        refuse(decision, TARGETS[kind], *arguments, site=SITE)
    return raised.value, recorder.calls


def test_refuse_gives_the_passed_not_found_for_a_missing_record_outside_the_activated_modes():
    error, calls = _outcome(_decision(AcsMode.LEGACY, found=False), TargetKind.OWNED, passed=True)

    assert calls == [("not_found", OBJECT_ID)]
    assert isinstance(error, AcsError)


def test_refuse_gives_the_passed_denied_for_any_other_no_outside_the_activated_modes():
    decision = _decision(AcsMode.LEGACY, verbs=frozenset({Verb.VIEW}), has_path=True)

    error, calls = _outcome(decision, TargetKind.OWNED, passed=True)

    assert calls == [("denied",)]
    assert isinstance(error, AcsError)


def test_refuse_gives_the_standard_not_found_without_a_passed_one_outside_the_activated_modes():
    error, calls = _outcome(_decision(AcsMode.LEGACY, found=False), TargetKind.OBJECT, passed=False)

    assert isinstance(error, AcsNotFoundError)
    assert calls == []


@pytest.mark.parametrize("mode", PASSIVE_MODES)
@pytest.mark.parametrize(
    ("kind", "decision"),
    [
        (TargetKind.OBJECT, {}),
        (TargetKind.OWNED, {"has_path": False}),
    ],
    ids=["object without a verb", "owned record without a path"],
)
def test_refuse_gives_the_standard_not_found_for_no_access_without_a_passed_one_outside_the_activated_modes(
    mode, kind, decision
):
    error, calls = _outcome(_decision(mode, **decision), kind, passed=False)

    assert isinstance(error, AcsNotFoundError)
    assert calls == []


def test_refuse_gives_the_default_denial_without_a_passed_one_outside_the_activated_modes():
    error, _ = _outcome(_decision(AcsMode.LEGACY, verbs=frozenset({Verb.VIEW})), TargetKind.OBJECT, passed=False)

    assert isinstance(error, AcsDenialError)
    assert error.code == 403
    assert error.message == "Access denied"
    assert error.help == ACCESS_DENIED_HELP
    assert error.details == {"acs_code": "access_denied"}


@pytest.mark.parametrize("kind", [TargetKind.OBJECT, TargetKind.OWNED])
def test_refuse_gives_the_passed_not_found_for_a_missing_record_in_activated_modes(kind):
    error, calls = _outcome(_decision(AcsMode.ENFORCE, found=False), kind, passed=True)

    assert calls == [("not_found", OBJECT_ID)]
    assert isinstance(error, AcsError)


@pytest.mark.parametrize("kind", [TargetKind.OBJECT, TargetKind.OWNED])
def test_refuse_gives_the_standard_not_found_for_a_missing_record_without_a_passed_one(kind):
    error, calls = _outcome(_decision(AcsMode.ENFORCE, found=False), kind, passed=False)

    assert isinstance(error, AcsNotFoundError)
    assert calls == []


def test_refuse_gives_not_found_for_an_object_without_a_verb():
    error, calls = _outcome(_decision(AcsMode.ENFORCE), TargetKind.OBJECT, passed=True)
    standard, standard_calls = _outcome(_decision(AcsMode.ENFORCE), TargetKind.OBJECT, passed=False)

    assert calls == [("not_found", OBJECT_ID)]
    assert isinstance(standard, AcsNotFoundError)
    assert standard_calls == []


@pytest.mark.parametrize("passed", [True, False])
def test_refuse_gives_access_denied_for_an_object_with_a_verb(passed):
    error, calls = _outcome(_decision(AcsMode.ENFORCE, verbs=frozenset({Verb.USE})), TargetKind.OBJECT, passed=passed)

    assert isinstance(error, AcsDenialError)
    assert error.details == {"acs_code": "access_denied"}
    assert calls == []


def test_refuse_gives_not_found_for_an_owned_record_without_a_path():
    error, calls = _outcome(_decision(AcsMode.ENFORCE, has_path=False), TargetKind.OWNED, passed=True)
    standard, standard_calls = _outcome(_decision(AcsMode.ENFORCE, has_path=False), TargetKind.OWNED, passed=False)

    assert calls == [("not_found", OBJECT_ID)]
    assert isinstance(standard, AcsNotFoundError)
    assert standard_calls == []


@pytest.mark.parametrize("passed", [True, False])
def test_refuse_gives_access_denied_for_an_owned_record_with_a_path(passed):
    error, calls = _outcome(_decision(AcsMode.ENFORCE, has_path=True), TargetKind.OWNED, passed=passed)

    assert isinstance(error, AcsDenialError)
    assert error.details == {"acs_code": "access_denied"}
    assert calls == []


@pytest.mark.parametrize("kind", [TargetKind.PROJECT, TargetKind.NONE])
@pytest.mark.parametrize("passed", [True, False])
def test_refuse_gives_access_denied_for_a_project_or_no_target_even_with_a_passed_denial(kind, passed):
    error, calls = _outcome(_decision(AcsMode.ENFORCE), kind, passed=passed)

    assert isinstance(error, AcsDenialError)
    assert error.code == 403
    assert error.details == {"acs_code": "access_denied"}
    assert calls == []


def test_the_standard_not_found_has_the_body_of_a_plain_404_without_an_acs_code():
    error = AcsNotFoundError()

    assert (error.code, error.message, error.details, error.help) == (404, "Not found", None, None)
