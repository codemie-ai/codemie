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

import pytest
from sqlalchemy import text

from codemie.clients.postgres import transactional_session
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.authorize import authorize
from codemie_acs.service.context import (
    AcsContext,
    AcsTime,
    get_request_context,
    make_context,
    reset_request_context,
    set_request_context,
)
from codemie_acs.service.decision import Target
from codemie_acs.testing import acs_seam
from tests.codemie_acs.capture import mode_reads, set_mode, settings_at_a_write, statements
from tests.codemie_acs.system_labels import LISTED_CONTEXT_OPERATION

SITE = "/v1/assistants/id/{assistant_id}"
READER = User(id="reader", username="reader", name="Reader")


@pytest.fixture
def use_context():
    tokens = []

    def use(context: AcsContext) -> AcsContext:
        tokens.append(set_request_context(context))
        return context

    yield use
    for token in reversed(tokens):
        reset_request_context(token)


def _check(context: AcsContext, assistant_id: str):
    return facade.check(context, "assistant.read", Target("assistant", assistant_id), SITE, model=Assistant)


def _set_epoch(sync_engine, epoch: int) -> None:
    with sync_engine.begin() as conn:
        conn.execute(text("UPDATE acs_mode SET epoch = :epoch"), {"epoch": epoch})


def test_each_stream_transaction_reads_once_and_a_changed_row_is_seen_by_the_next(
    seeded, owner, sync_engine, use_context
):
    use_context(make_context(owner, "corr", stream=True))
    assistant_id = seeded.assistant_id("P")

    with statements() as first_executed, transactional_session() as first:
        first_decision = _check(get_request_context(), assistant_id)
        first_settings = settings_at_a_write(first)

    set_mode(sync_engine, AcsMode.ENFORCE)
    _set_epoch(sync_engine, 7)

    with statements() as second_executed, transactional_session() as second:
        second_decision = _check(get_request_context(), assistant_id)
        second_settings = settings_at_a_write(second)

    assert len(mode_reads(first_executed)) == 1
    assert len(mode_reads(second_executed)) == 1
    assert (first_decision.mode, first_settings["acs.epoch"]) == (AcsMode.LEGACY, "1")
    assert (second_decision.mode, second_settings["acs.epoch"]) == (AcsMode.ENFORCE, "7")


def test_a_filled_time_part_does_not_override_the_mode_of_the_test_seam():
    context = make_context(READER, "corr")
    context.time.get_or_fill(lambda: AcsTime(AcsMode.LEGACY, 1, None))

    with acs_seam(mode=AcsMode.ENFORCE):
        decision = authorize(context, LISTED_CONTEXT_OPERATION.name, None)

    assert decision.mode is AcsMode.ENFORCE
