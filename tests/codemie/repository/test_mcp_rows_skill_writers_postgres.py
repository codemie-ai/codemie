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

"""Every skill writer stores `mcp_servers` as rows in the skill's write (EPMCDME-16490).

Writers of the list: `SkillService.create_skill` / `update_skill` / `delete_skill` and the
`SkillRepository` dict paths under them. Writers of other columns (reaction counts, a plain field
update, attach/detach on an assistant) leave the skill and assistant rows as they were.
"""

# ruff: noqa: F811  (the `pg_engine` fixture is imported from mcp_rows_pg_support)

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from codemie.repository.skill_repository import SkillRepository
from codemie.rest_api.models.assistant import Assistant, MCPServerDetails
from codemie.rest_api.models.skill import Skill, SkillCreateRequest, SkillUpdateRequest
from codemie.rest_api.security.user import User
from codemie.service import skill_service
from codemie.service.skill_service import SkillService
from tests.codemie.rest_api.models.mcp_rows_pg_support import (
    LIVE,
    LIVE_2,
    Statements,
    as_rows,
    assistant_row_ids,
    entry,
    pg_engine,  # noqa: F401 - fixture
    requires_pg,
    skill_row_ids,
    skill_rows,
    submitted,
)

pytestmark = requires_pg

USER = User(id="u1", username="u1", name="User One")
CONTENT = "Use this skill to do the thing. " * 5


@pytest.fixture
def quiet_skill_service(monkeypatch):
    monkeypatch.setattr(skill_service, "SkillMonitoringService", MagicMock())
    monkeypatch.setattr(SkillService, "_raise_if_no_access", staticmethod(lambda *a, **k: None))
    monkeypatch.setattr(skill_service, "compute_bundle_warning", lambda skill: None)
    monkeypatch.setattr(skill_service.Ability, "can", lambda self, action, item: True)


def _servers(entries: list[dict]) -> list[MCPServerDetails]:
    return [MCPServerDetails(**e) for e in entries]


def _created(entries=None) -> str:
    return SkillRepository.create(
        {
            "name": "skill-a",
            "description": "d",
            "content": "c",
            "mcp_servers": submitted() if entries is None else entries,
        }
    ).id


def test_service_create_stores_the_submitted_list(pg_engine, quiet_skill_service):
    request = SkillCreateRequest(
        name="skill-a",
        description="a skill for tests",
        content=CONTENT,
        project="demo",
        mcp_servers=_servers(submitted()),
    )

    response = SkillService.create_skill(request, USER)

    assert skill_rows(pg_engine, response.id) == as_rows(submitted())
    assert [s.name for s in SkillRepository.get_by_id(response.id).mcp_servers] == [e["name"] for e in submitted()]


def test_service_update_replaces_the_list(pg_engine, quiet_skill_service):
    skill_id = _created([entry("old", LIVE)])
    new_list = [entry("first", LIVE_2), *submitted()]

    SkillService.update_skill(skill_id, SkillUpdateRequest(mcp_servers=_servers(new_list)), USER)

    assert skill_rows(pg_engine, skill_id) == as_rows(new_list)


def test_service_update_of_another_field_keeps_row_ids(pg_engine, quiet_skill_service):
    skill_id = _created()
    before = skill_row_ids(pg_engine, skill_id)

    with Statements(pg_engine) as statements:
        SkillService.update_skill(skill_id, SkillUpdateRequest(description="a new description"), USER)

    assert statements.row_writes == []
    assert skill_row_ids(pg_engine, skill_id) == before


def test_repository_dict_update_with_the_same_list_writes_no_rows(pg_engine):
    skill_id = _created()
    before = skill_row_ids(pg_engine, skill_id)

    with Statements(pg_engine) as statements:
        SkillRepository.update(skill_id, {"mcp_servers": submitted(), "description": "same servers"})

    assert statements.row_writes == []
    assert skill_row_ids(pg_engine, skill_id) == before


def test_repository_dict_update_to_empty_list_removes_rows(pg_engine):
    skill_id = _created()

    SkillRepository.update(skill_id, {"mcp_servers": []})

    assert skill_rows(pg_engine, skill_id) == []


def test_service_delete_cascades_the_rows_and_keeps_assistant_rows(pg_engine, quiet_skill_service):
    skill_id = _created()
    other_id = _created([entry("other", LIVE)])
    assistant = Assistant(name="a", description="d", system_prompt="p", skill_ids=[skill_id], mcp_servers=submitted())
    assistant.save()
    assistant_before = assistant_row_ids(pg_engine, assistant.id)

    SkillService.delete_skill(skill_id, USER)

    assert skill_rows(pg_engine, skill_id) == []
    assert skill_rows(pg_engine, other_id) == as_rows([entry("other", LIVE)])
    assert assistant_row_ids(pg_engine, assistant.id) == assistant_before
    assert Assistant.get_by_id(assistant.id).skill_ids == []


def test_reaction_counts_leave_rows(pg_engine):
    skill_id = _created()
    before = skill_row_ids(pg_engine, skill_id)

    with Statements(pg_engine) as statements:
        SkillRepository.update_reaction_counts(skill_id, 3, 1)

    assert statements.row_writes == []
    assert skill_row_ids(pg_engine, skill_id) == before


def test_attach_and_detach_on_an_assistant_leave_both_row_sets(pg_engine, quiet_skill_service):
    skill_id = _created()
    assistant = Assistant(name="a", description="d", system_prompt="p", mcp_servers=submitted())
    assistant.save()
    skill_before = skill_row_ids(pg_engine, skill_id)
    assistant_before = assistant_row_ids(pg_engine, assistant.id)

    with Statements(pg_engine) as statements:
        SkillService.attach_skill_to_assistant(assistant.id, skill_id, USER)
        SkillService.detach_skill_from_assistant(assistant.id, skill_id, USER)

    assert statements.row_writes == []
    assert skill_row_ids(pg_engine, skill_id) == skill_before
    assert assistant_row_ids(pg_engine, assistant.id) == assistant_before


def test_unsaved_skill_copy_writes_nothing(pg_engine):
    skill = SkillRepository.get_by_id(_created())

    with Statements(pg_engine) as statements:
        copy = Skill(**skill.model_dump())

    assert [s.name for s in copy.mcp_servers] == [e["name"] for e in submitted()]
    assert statements.writes == []
