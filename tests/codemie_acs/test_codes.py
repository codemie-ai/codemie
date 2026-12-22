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
from codemie_acs.service.decision import ObjectDecision
from codemie_acs.service.errors import AcsError
from codemie_acs.service.mode import AcsMode
from codemie_acs.vocabulary import Verb

OBJECT_ID = "assistant-1"
SITE = "/v1/assistants/id/{assistant_id}"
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
        refuse(replace(decision, mode=mode), OBJECT_ID, recorder.not_found, recorder.denied, site=SITE)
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
        refuse(replace(USE_ONLY, mode=mode), OBJECT_ID, recorder.not_found, recorder.denied, site=SITE)

    assert raised.value.code == 403
    assert raised.value.details == {"acs_code": "access_denied"}
    assert recorder.calls == []
