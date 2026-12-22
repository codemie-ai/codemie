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
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import or_, select

from codemie.clients.postgres import get_session
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app as main_app
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.conversation import Conversation
from codemie.rest_api.models.skill import Skill
from codemie.rest_api.models.usage.assistant_user_mapping import AssistantUserMapping
from codemie.rest_api.security.authentication import authenticate, finish_authentication
from codemie.rest_api.security.user import User
from codemie_acs import bootstrap
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.rest_api.security import Visible
from codemie_acs.service.decision import ListAccess
from codemie_acs.vocabulary import ObjectType
from tests.codemie_acs.acs_rows import (
    add_lifetime,
    add_object,
    assign_permissions,
    write_acs_rows,
    write_admin_assignments,
    write_member_assignments,
)
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.legacy_rows import save_conversation, save_skill
from tests.codemie_acs.login import load_user
from tests.codemie_acs.owned_classes import GOVERNED_HOST_OPERATION, declare_owned_classes, save_governed_host_record
from tests.codemie_acs.seed import ALPHA, OWNER, Seeded, seed

SKILL_ROUTE = "/test-skills"
MISMATCHED_ROUTE = "/test-assistants-as-workflows"
OWNED_ROUTE = "/test-owned-mappings"
ADMIN_ROUTE = "/test-admin-conversations"
ADMIN_MISMATCHED_ROUTE = "/test-assistants-as-admin-conversations"
ADMIN = "AD"
ADMIN_LIST_OPERATION = "conversation.admin-list"
OUTSIDER = "X"
CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}


def _ids(access: ListAccess) -> list[str]:
    with get_session() as session:
        rows = session.execute(select(Skill.id).where(or_(*access.arms)), access.params).scalars()
        return sorted(rows)


def _client(user: User) -> TestClient:
    test_app = FastAPI()
    test_app.add_exception_handler(ExtendedHTTPException, main_app.exception_handlers[ExtendedHTTPException])
    bootstrap.install(test_app)

    async def with_ending(request: Request) -> User:
        return finish_authentication(request, user)

    test_app.dependency_overrides[authenticate] = with_ending

    @test_app.get(SKILL_ROUTE)
    def skills(access: ListAccess = Depends(Visible(Skill, "skill.list"))):
        return {"ids": _ids(access)}

    @test_app.get(MISMATCHED_ROUTE)
    def mismatched(access: ListAccess = Depends(Visible(Assistant, "workflow.list"))):
        return {"ids": []}

    @test_app.get(OWNED_ROUTE)
    def owned(access: ListAccess = Depends(Visible(AssistantUserMapping, GOVERNED_HOST_OPERATION))):
        with get_session() as session:
            rows = session.execute(select(AssistantUserMapping.id).where(or_(*access.arms)), access.params).scalars()
            return {"ids": sorted(rows)}

    @test_app.get(ADMIN_ROUTE)
    def admin(access: ListAccess = Depends(Visible(Conversation, ADMIN_LIST_OPERATION))):
        with get_session() as session:
            rows = session.execute(select(Conversation.id).where(or_(*access.arms)), access.params).scalars()
            return {"ids": sorted(rows)}

    @test_app.get(ADMIN_MISMATCHED_ROUTE)
    def admin_mismatched(access: ListAccess = Depends(Visible(Assistant, ADMIN_LIST_OPERATION))):
        return {"ids": []}

    return TestClient(test_app)


@pytest.fixture
def seeded(sync_engine) -> Seeded:
    return seed(sync_engine)


@pytest.fixture
def skill(sync_engine, seeded) -> Skill:
    lifetimes = write_acs_rows(sync_engine, seeded)
    write_member_assignments(sync_engine, seeded)
    write_admin_assignments(sync_engine, seeded, lifetimes[ALPHA])
    saved = save_skill(project=ALPHA)
    add_object(sync_engine, ObjectType.SKILL, saved.id, seeded.user_id(OWNER), lifetimes[ALPHA])
    return saved


def _client_of(seeded: Seeded, reader: str) -> TestClient:
    return _client(load_user(seeded.users[reader]))


def test_a_route_declaring_visible_for_a_skill_answers_with_the_rows_of_the_query_form(sync_engine, seeded, skill):
    set_mode(sync_engine, AcsMode.ENFORCE)

    holder = _client_of(seeded, ADMIN).get(SKILL_ROUTE)
    outsider = _client_of(seeded, OUTSIDER).get(SKILL_ROUTE)

    assert holder.status_code == 200
    assert holder.json() == {"ids": [skill.id]}
    assert outsider.status_code == 200
    assert outsider.json() == {"ids": []}


@pytest.mark.parametrize("mode", [AcsMode.LEGACY, AcsMode.ENFORCE])
def test_a_route_declaring_visible_for_an_operation_of_another_type_answers_with_the_500_envelope(
    mode, sync_engine, seeded, skill, captured_logs
):
    set_mode(sync_engine, mode)

    response = _client_of(seeded, ADMIN).get(MISMATCHED_ROUTE)

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert len([record for record in captured_logs if record.message.startswith("acs_check_failed:")]) == 1


def test_a_route_declaring_visible_for_a_type_with_no_legacy_filter_answers_with_the_500_envelope_in_legacy(
    sync_engine, seeded, skill, captured_logs
):
    set_mode(sync_engine, AcsMode.LEGACY)

    response = _client_of(seeded, ADMIN).get(SKILL_ROUTE)

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert len([record for record in captured_logs if record.message.startswith("acs_check_failed:")]) == 1


def test_a_route_declaring_visible_for_a_declared_owned_class_answers_with_the_rows_of_the_query_form(
    sync_engine, seeded, skill, monkeypatch
):
    declare_owned_classes(monkeypatch)
    set_mode(sync_engine, AcsMode.ENFORCE)
    owner_id = seeded.user_id(OWNER)
    project_key = add_lifetime(sync_engine, (owner_id,))
    add_object(sync_engine, ObjectType.ASSISTANT, "assistant-1", seeded.user_id(ADMIN), project_key)
    assign_permissions(sync_engine, owner_id, ["mapping:manage"], project_key)
    record = save_governed_host_record(owner_id, "assistant-1")
    save_governed_host_record(seeded.user_id(ADMIN), "assistant-1")

    owner = _client_of(seeded, OWNER).get(OWNED_ROUTE)
    outsider = _client_of(seeded, OUTSIDER).get(OWNED_ROUTE)

    assert owner.status_code == 200
    assert owner.json() == {"ids": [record]}
    assert outsider.status_code == 200
    assert outsider.json() == {"ids": []}


def test_a_route_declaring_visible_for_the_admin_list_answers_with_the_rows_of_the_query_form(
    sync_engine, seeded, skill
):
    set_mode(sync_engine, AcsMode.ENFORCE)
    conversation = save_conversation()

    holder = _client_of(seeded, ADMIN).get(ADMIN_ROUTE)
    outsider = _client_of(seeded, OUTSIDER).get(ADMIN_ROUTE)

    assert holder.status_code == 200
    assert holder.json() == {"ids": [str(conversation.id)]}
    assert outsider.status_code == 200
    assert outsider.json() == {"ids": []}


@pytest.mark.parametrize("mode", [AcsMode.LEGACY, AcsMode.ENFORCE])
def test_a_route_declaring_visible_for_the_admin_list_on_the_assistant_answers_with_the_500_envelope(
    mode, sync_engine, seeded, skill, captured_logs
):
    set_mode(sync_engine, mode)

    response = _client_of(seeded, ADMIN).get(ADMIN_MISMATCHED_ROUTE)

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    assert len([record for record in captured_logs if record.message.startswith("acs_check_failed:")]) == 1
