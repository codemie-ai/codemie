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

import logging
from collections.abc import Iterator
from contextvars import copy_context

import pytest

from codemie.configs.logger import logger
from codemie.rest_api.security.user import User
from codemie_acs.context_api import enter_worker_context, subject_context
from codemie_acs.service.context import (
    AcsChannel,
    AcsContext,
    SubjectType,
    get_request_context,
    make_context,
    reset_request_context,
    set_request_context,
)
from tests.codemie_acs.capture import Logged

CALLER = User(id="caller", username="caller", name="Caller")
OTHER = User(id="other", username="other", name="Other")
CORRELATION_ID = "corr-1"


@pytest.fixture
def debug_level() -> Iterator[None]:
    previous = logger.level
    logger.setLevel(logging.DEBUG)
    yield
    logger.setLevel(previous)


def _worker_lines(records: list[Logged]) -> list[str]:
    return [record.message for record in records if record.message.startswith("acs_worker_context")]


def _with_request_context() -> AcsContext:
    context = make_context(CALLER, CORRELATION_ID)
    set_request_context(context)
    return context


def test_an_identity_only_worker_keeps_the_identity_fields_and_has_no_time_part() -> None:
    def run() -> tuple[AcsContext, AcsContext | None]:
        caller = _with_request_context()
        enter_worker_context(keep_time=False)
        return caller, get_request_context()

    caller, worker = copy_context().run(run)

    assert worker is not caller
    assert worker.caller == caller.caller
    assert worker.effective_subject == caller.effective_subject
    assert worker.correlation_id == caller.correlation_id
    assert worker.credential_subject == caller.credential_subject
    assert worker.delegation_source == caller.delegation_source
    assert worker.channel is caller.channel
    assert worker.time is None


def test_the_debug_line_names_the_subject_channel_correlation_id_and_a_request_time_part(
    debug_level: None, captured_logs: list[Logged]
) -> None:
    def run() -> None:
        _with_request_context()
        enter_worker_context(keep_time=True)

    copy_context().run(run)

    assert _worker_lines(captured_logs) == [
        "acs_worker_context: subject=caller, channel=user_token, correlation_id=corr-1, time_part=request, domain=acs"
    ]
    assert all(record.level == logging.DEBUG for record in captured_logs)


def test_the_debug_line_reports_no_time_part_for_an_identity_only_worker(
    debug_level: None, captured_logs: list[Logged]
) -> None:
    def run() -> None:
        _with_request_context()
        enter_worker_context(keep_time=False)

    copy_context().run(run)

    assert _worker_lines(captured_logs) == [
        "acs_worker_context: subject=caller, channel=user_token, correlation_id=corr-1, time_part=none, domain=acs"
    ]


def test_the_debug_line_names_no_subject_when_there_is_no_context(
    debug_level: None, captured_logs: list[Logged]
) -> None:
    copy_context().run(enter_worker_context, keep_time=False)

    assert _worker_lines(captured_logs) == [
        "acs_worker_context: subject=none, channel=none, correlation_id=none, time_part=none, domain=acs"
    ]


def test_a_subject_context_sets_an_identity_only_user_context() -> None:
    with subject_context(OTHER, CORRELATION_ID, channel=AcsChannel.TEAMS) as context:
        assert get_request_context() is context
        assert context.effective_subject.id == OTHER.id
        assert context.effective_subject.type is SubjectType.USER
        assert context.effective_subject.user is OTHER
        assert context.caller == context.effective_subject
        assert context.correlation_id == CORRELATION_ID
        assert context.channel is AcsChannel.TEAMS
        assert context.time is None


def test_a_subject_context_restores_the_caller_context_on_exit_and_on_error() -> None:
    outer = make_context(CALLER, CORRELATION_ID)
    token = set_request_context(outer)
    try:
        with subject_context(OTHER, None):
            assert get_request_context() is not outer
        assert get_request_context() is outer
        with pytest.raises(RuntimeError), subject_context(OTHER, None):
            raise RuntimeError("boom")
        assert get_request_context() is outer
    finally:
        reset_request_context(token)
