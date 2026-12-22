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

from unittest.mock import MagicMock

import pytest
from sqlalchemy import column, or_, select, table, text
from sqlalchemy.dialects import postgresql

from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.security.user import User
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.context import make_context
from codemie_acs.service.registry.entries import GovernedHost, OwnedClassEntry
from codemie_acs.testing import DIRECT_CALL_SITE, AcsSeam, acs_seam, seam_list_access
from codemie_acs.vocabulary import ObjectType

LIST_OPERATION = "assistant.list"
ADMIN_LIST_OPERATION = "conversation.admin-list"
OWNED_OPERATION = "records.list"
PASSIVE_AND_ACTIVATED = [AcsMode.LEGACY, AcsMode.ENFORCE]
VERDICTS = [True, False]

_RECORDS = table("records", column("id"), column("owner_id"), column("assistant_id"))
HOST_LESS_CLASS = OwnedClassEntry(
    table=_RECORDS, id_column=_RECORDS.c.id, owner=_RECORDS.c.owner_id, operations=(OWNED_OPERATION,)
)
ASSISTANT_HOSTED_CLASS = OwnedClassEntry(
    table=_RECORDS,
    id_column=_RECORDS.c.id,
    owner=_RECORDS.c.owner_id,
    operations=(OWNED_OPERATION,),
    host=GovernedHost(ObjectType.ASSISTANT, _RECORDS.c.assistant_id),
)


def _user() -> User:
    return User(id="reader-1", username="reader", name="Reader")


def _sql(element) -> str:
    return str(element.compile(dialect=postgresql.dialect()))


def _seam(**arguments) -> AcsSeam:
    return AcsSeam(
        verdict=arguments.get("verdict", True),
        verbs=arguments.get("verbs"),
        mode=arguments.get("mode", AcsMode.LEGACY),
        after_revert=False,
    )


@pytest.mark.parametrize("verdict", VERDICTS)
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_the_typed_list_has_a_constant_arm_and_a_false_path_term(mode, verdict):
    with acs_seam(verdict=verdict, mode=mode):
        access = seam_list_access(_user(), Assistant, LIST_OPERATION)

    assert [_sql(arm) for arm in access.arms] == ["true" if verdict else "false"]
    assert _sql(access.path_term) == "false"
    assert access.params == {}
    assert access.page_reader is not None


@pytest.mark.parametrize("verdict", VERDICTS)
def test_the_typed_list_in_legacy_has_no_columns(verdict):
    with acs_seam(verdict=verdict, mode=AcsMode.LEGACY):
        access = seam_list_access(_user(), Assistant, LIST_OPERATION)

    assert (access.verbs, access.operations, access.fields) == (None, None, None)


def test_the_typed_list_in_enforce_has_constant_columns_with_literal_keys():
    with acs_seam(mode=AcsMode.ENFORCE):
        access = seam_list_access(_user(), Assistant, LIST_OPERATION)

    columns = _sql(select(access.verbs, access.operations, access.fields))
    assert access.operations is not None
    assert access.fields is not None
    assert "jsonb_build_object('a2a-task.cancel', true," in columns
    assert "'assistant.read', true" in columns
    assert "'system_prompt', 'editable'" in columns
    assert "%(" not in columns


def test_the_typed_list_columns_follow_the_seam_verbs():
    with acs_seam(verbs={"view"}, mode=AcsMode.ENFORCE):
        access = seam_list_access(_user(), Assistant, LIST_OPERATION)

    columns = _sql(select(access.verbs, access.operations, access.fields))
    assert "ARRAY['VIEW']" in columns
    assert "'assistant.read', true" in columns
    assert "'assistant.update', false" in columns
    assert "'system_prompt', 'hidden'" in columns


def test_the_typed_list_columns_hold_no_grant_when_the_verdict_is_false():
    with acs_seam(verdict=False, mode=AcsMode.ENFORCE):
        access = seam_list_access(_user(), Assistant, LIST_OPERATION)

    columns = _sql(select(access.verbs, access.operations, access.fields))
    assert "ARRAY[]" in columns
    assert "'assistant.read', false" in columns
    assert "true" not in columns


@pytest.mark.parametrize("verdict", VERDICTS)
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_the_admin_list_is_a_filter_only_access(mode, verdict):
    with acs_seam(verdict=verdict, mode=mode):
        access = seam_list_access(_user(), Conversation, ADMIN_LIST_OPERATION)

    assert [_sql(arm) for arm in access.arms] == ["true" if verdict else "false"]
    assert _sql(access.path_term) == "false"
    assert _sql(access.marketplace_limit) == "true"
    assert (access.verbs, access.operations, access.fields) == (None, None, None)
    assert access.params == {}


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_the_admin_list_gives_no_page_reader(mode):
    seam = _seam(mode=mode)

    access = seam.list_access(seam.context(_user()), ObjectType.CONVERSATION, ADMIN_LIST_OPERATION, Conversation)

    assert access.page_reader is None


def test_the_admin_list_has_no_verb_so_any_verb_opens_it():
    with acs_seam(verbs={"view"}, mode=AcsMode.ENFORCE):
        opened = seam_list_access(_user(), Conversation, ADMIN_LIST_OPERATION)
    with acs_seam(verbs=set(), mode=AcsMode.ENFORCE):
        closed = seam_list_access(_user(), Conversation, ADMIN_LIST_OPERATION)

    assert _sql(opened.arms[0]) == "true"
    assert _sql(closed.arms[0]) == "false"


@pytest.mark.parametrize("owned", [HOST_LESS_CLASS, ASSISTANT_HOSTED_CLASS], ids=["host-less", "assistant-hosted"])
@pytest.mark.parametrize(
    ("seam_arguments", "expected"),
    [({}, "true"), ({"verdict": False}, "false"), ({"verbs": {"view"}}, "true"), ({"verbs": set()}, "false")],
    ids=["all-verbs", "no-verbs", "one-verb", "empty-verbs"],
)
def test_the_owned_list_is_a_filter_only_access(owned, seam_arguments, expected):
    seam = _seam(**seam_arguments)

    access = seam.list_access(seam.context(_user()), owned, OWNED_OPERATION, Assistant)

    assert [_sql(arm) for arm in access.arms] == [expected]
    assert _sql(access.path_term) == "false"
    assert _sql(access.marketplace_limit) == "true"
    assert (access.verbs, access.operations, access.fields, access.page_reader) == (None, None, None, None)


COLUMN_KEYS = {"verbs", "operations", "fields"}


class _OwnedModel:
    __table__ = _RECORDS


def _list_text(user: User, model, operation: str):
    return facade.list_text(make_context(user, None), operation, DIRECT_CALL_SITE, model=model)


@pytest.mark.parametrize("verdict", VERDICTS)
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_the_typed_list_text_has_a_constant_filter_and_a_false_path_term(mode, verdict):
    with acs_seam(verdict=verdict, mode=mode):
        raw = _list_text(_user(), Assistant, LIST_OPERATION)

    assert raw.filter == ("(true)" if verdict else "(false)")
    assert raw.path_term == "(false)"
    assert raw.page_reader is not None
    assert raw.params == {}


def test_the_typed_list_text_in_legacy_has_no_columns():
    with acs_seam(mode=AcsMode.LEGACY):
        raw = _list_text(_user(), Assistant, LIST_OPERATION)

    assert raw.columns == {}


def test_the_typed_list_text_in_enforce_has_the_three_columns():
    with acs_seam(verbs={"view"}, mode=AcsMode.ENFORCE):
        raw = _list_text(_user(), Assistant, LIST_OPERATION)

    assert set(raw.columns) == COLUMN_KEYS
    assert "ARRAY['VIEW']" in raw.columns["verbs"]
    assert "'assistant.update', false" in raw.columns["operations"]
    assert "'system_prompt', 'hidden'" in raw.columns["fields"]


@pytest.mark.parametrize("verdict", VERDICTS)
@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_the_admin_list_text_is_a_filter_with_no_columns(mode, verdict):
    with acs_seam(verdict=verdict, mode=mode):
        raw = _list_text(_user(), Conversation, ADMIN_LIST_OPERATION)

    assert raw.filter == ("(true)" if verdict else "(false)")
    assert raw.path_term == "(false)"
    assert raw.marketplace_limit == "(true)"
    assert raw.columns == {}


@pytest.mark.parametrize(
    ("seam_arguments", "expected"),
    [({}, "true"), ({"verdict": False}, "false"), ({"verbs": {"view"}}, "true"), ({"verbs": set()}, "false")],
    ids=["all-verbs", "no-verbs", "one-verb", "empty-verbs"],
)
def test_the_owned_list_text_is_a_filter_with_no_columns(seam_arguments, expected):
    seam = _seam(**seam_arguments)

    raw = seam.list_text(seam.context(_user()), HOST_LESS_CLASS, OWNED_OPERATION, _OwnedModel)

    assert raw.filter == f"({expected})"
    assert raw.path_term == "(false)"
    assert raw.columns == {}
    assert raw.page_reader is None
    assert raw.params == {}


def _executed_on_a_mocked_session(statement) -> tuple[list, str]:
    session = MagicMock()
    session.execute.return_value.all.return_value = []
    rows = session.execute(statement).all()
    return rows, _sql(session.execute.call_args.args[0])


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_the_list_text_goes_into_one_statement_that_a_mocked_session_accepts(mode):
    with acs_seam(verdict=False, mode=mode):
        raw = _list_text(_user(), Assistant, LIST_OPERATION)
    columns = "".join(f", {expression} AS {name}" for name, expression in raw.columns.items())

    rows, executed = _executed_on_a_mocked_session(
        text(f"SELECT id{columns} FROM assistants WHERE ({raw.filter} OR {raw.path_term}) AND {raw.marketplace_limit}")
    )

    assert rows == []
    assert executed.endswith("FROM assistants WHERE ((false) OR (false)) AND (true)")
    assert "%(" not in executed


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_the_admin_list_goes_into_one_statement_that_a_mocked_session_accepts(mode):
    with acs_seam(verdict=False, mode=mode):
        access = seam_list_access(_user(), Conversation, ADMIN_LIST_OPERATION)

    rows, executed = _executed_on_a_mocked_session(
        select(Conversation.id).where(or_(*access.arms, access.path_term), access.marketplace_limit)
    )

    assert rows == []
    assert executed == "SELECT conversations.id \nFROM conversations \nWHERE false"


def test_the_owned_list_goes_into_one_statement_that_a_mocked_session_accepts():
    seam = _seam(verdict=False)
    access = seam.list_access(seam.context(_user()), HOST_LESS_CLASS, OWNED_OPERATION, _OwnedModel)

    rows, executed = _executed_on_a_mocked_session(
        select(_RECORDS.c.id).where(or_(*access.arms, access.path_term), access.marketplace_limit)
    )

    assert rows == []
    assert executed == "SELECT records.id \nFROM records \nWHERE false"
