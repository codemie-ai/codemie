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

from codemie.configs.logger import logger
from codemie.rest_api.security.user import User
from codemie_acs.service.decision import ObjectDecision, user_abilities
from codemie_acs.service.errors import AcsError, raise_check_failed
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry import registration_for
from codemie_acs.vocabulary import Verb


@dataclasses.dataclass(frozen=True)
class _Logged:
    message: str
    level: int
    exc_info: tuple | None


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[_Logged] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(_Logged(record.getMessage(), record.levelno, record.exc_info))


@pytest.fixture
def captured_logs():
    handler = _Capture()
    logger.handlers.insert(0, handler)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)


def _decision(*verbs: Verb) -> ObjectDecision:
    return ObjectDecision(object=object(), found=True, verbs=frozenset(verbs), mode=AcsMode.LEGACY)


def test_user_abilities_use_only_reads():
    assert user_abilities(_decision(Verb.USE)) == ["read"]


def test_user_abilities_edit_writes_without_delete():
    assert user_abilities(_decision(Verb.EDIT)) == ["read", "write"]


def test_user_abilities_none():
    assert user_abilities(_decision()) == []


def test_registration_for_a_model_without_a_table_is_none():
    assert registration_for(User) is None


def test_raise_check_failed_logs_once_and_raises(captured_logs):
    with pytest.raises(AcsError):
        raise_check_failed("/x/{id}", "c")

    assert [r.message for r in captured_logs] == ["acs_check_failed: site=/x/{id}, cause=c, domain=acs"]
    assert captured_logs[0].level == logging.ERROR
    assert captured_logs[0].exc_info is None


def test_raise_check_failed_attaches_exception_info(captured_logs):
    cause = RuntimeError("boom")

    with pytest.raises(AcsError):
        raise_check_failed("/x/{id}", "c", cause)

    assert len(captured_logs) == 1
    assert captured_logs[0].message == "acs_check_failed: site=/x/{id}, cause=c, domain=acs"
    assert captured_logs[0].exc_info is not None
    assert captured_logs[0].exc_info[1].__cause__ is cause


def test_raise_check_failed_names_site_in_formatted_exception(captured_logs):
    cause = RuntimeError("boom")

    with pytest.raises(AcsError):
        raise_check_failed("/x/{id}", "c", cause)

    rendered = logging.Formatter().formatException(captured_logs[0].exc_info)

    assert "RuntimeError: boom" in rendered
    assert "acs_check_failed: site=/x/{id}, cause=c, domain=acs" in rendered
