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
from sqlalchemy import select, text

from codemie.clients.postgres import get_session
from codemie.core.hosted_applications import access
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.settings import CredentialTypes, SettingType
from codemie_acs.service.registry.entries import TypeRuleEntry
from codemie_acs.service.registry.type_rules import TYPE_RULES
from codemie_acs.vocabulary import ObjectType
from tests.codemie_acs import legacy_rows

RULES = {entry.type: entry for entry in TYPE_RULES}
OWNER = legacy_rows.OWNER_ID
PROJECT = legacy_rows.PROJECT


def _read(entry: TypeRuleEntry, row_id: str):
    columns = [entry.id_column, entry.owner]
    if entry.project is not None:
        columns.append(entry.project)
    query = select(*columns).select_from(entry.table).where(entry.id_column == row_id)
    if entry.row_condition is not None:
        query = query.where(entry.row_condition)
    with get_session() as session:
        return session.execute(query).all()


def _selected_ids(entry: TypeRuleEntry) -> set[str]:
    query = select(entry.id_column).select_from(entry.table)
    if entry.row_condition is not None:
        query = query.where(entry.row_condition)
    with get_session() as session:
        return set(session.execute(query).scalars())


@pytest.mark.parametrize(
    ("object_type", "save", "expected_project"),
    [
        (ObjectType.ASSISTANT, legacy_rows.save_assistant, PROJECT),
        (ObjectType.DATA_SOURCE, legacy_rows.save_index, PROJECT),
        (ObjectType.WORKFLOW, legacy_rows.save_workflow, PROJECT),
        (ObjectType.INTEGRATION, legacy_rows.save_setting, PROJECT),
        (ObjectType.SKILL, legacy_rows.save_skill, PROJECT),
        (ObjectType.CONVERSATION, legacy_rows.save_conversation, None),
    ],
)
def test_a_saved_row_gives_back_its_id_owner_and_project(object_type, save, expected_project):
    entry = RULES[object_type]
    saved = save()

    rows = _read(entry, saved.id)

    expected = (saved.id, OWNER) if expected_project is None else (saved.id, OWNER, expected_project)
    assert [tuple(row) for row in rows] == [expected]


def test_an_assistant_with_sql_null_created_by_is_owned_by_its_creator():
    saved = legacy_rows.save_assistant(creator="the-creator")
    entry = RULES[ObjectType.ASSISTANT]
    with get_session() as session:
        session.execute(text("UPDATE assistants SET created_by = NULL WHERE id = :id"), {"id": saved.id})
        session.commit()
        stored = session.execute(
            text("SELECT created_by IS NULL FROM assistants WHERE id = :id"), {"id": saved.id}
        ).scalar_one()

    assert stored is True
    assert [row[1] for row in _read(entry, saved.id)] == ["the-creator"]


def test_an_assistant_with_json_null_created_by_is_owned_by_its_creator():
    saved = legacy_rows.save_assistant(created_by=CreatedByUser(id=OWNER), creator="the-creator")
    entry = RULES[ObjectType.ASSISTANT]
    with get_session() as session:
        session.execute(text("UPDATE assistants SET created_by = 'null'::jsonb WHERE id = :id"), {"id": saved.id})
        session.commit()

    assert [row[1] for row in _read(entry, saved.id)] == ["the-creator"]


def test_an_assistant_with_a_created_by_is_owned_by_that_user():
    saved = legacy_rows.save_assistant(creator="the-creator")
    entry = RULES[ObjectType.ASSISTANT]

    assert [row[1] for row in _read(entry, saved.id)] == [OWNER]


def test_the_row_condition_selects_a_project_integration_only():
    project = legacy_rows.save_setting()
    user = legacy_rows.save_setting(setting_type=SettingType.USER)
    scheduler = legacy_rows.save_setting(credential_type=CredentialTypes.SCHEDULER)
    webhook = legacy_rows.save_setting(credential_type=CredentialTypes.WEBHOOK)
    teams = legacy_rows.save_setting(credential_type=CredentialTypes.MS_TEAMS)

    selected = _selected_ids(RULES[ObjectType.INTEGRATION])

    assert project.id in selected
    assert not {user.id, scheduler.id, webhook.id, teams.id} & selected


def test_a_saved_hosted_application_gives_back_its_id_as_text_its_owner_and_project():
    entry = RULES[ObjectType.HOSTED_APPLICATION]
    saved = legacy_rows.save_hosted_application()

    rows = _read(entry, str(saved.id))

    assert [tuple(row) for row in rows] == [(str(saved.id), OWNER, PROJECT)]
    assert isinstance(rows[0][0], str)


def test_the_suspended_flag_is_true_only_for_a_suspended_application():
    entry = RULES[ObjectType.HOSTED_APPLICATION]
    suspended = legacy_rows.save_hosted_application(security_state=access.SECURITY_SUSPENDED)
    clear = legacy_rows.save_hosted_application(security_state=access.SECURITY_CLEAR)
    ids = [str(suspended.id), str(clear.id)]

    with get_session() as session:
        rows = session.execute(
            select(entry.id_column, entry.suspended_flag).select_from(entry.table).where(entry.id_column.in_(ids))
        ).all()

    assert dict(rows) == {str(suspended.id): True, str(clear.id): False}
