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

"""Every assistant writer stores `mcp_servers` as rows in the asset's write (EPMCDME-16490).

Writers of the list: create, clone, import, update (owner edit with its version), rollback,
sub-assistant publish, preconfigured script, delete (cascade). Copies that are never added
(`apply_version_to_assistant`, the chat copy in `_ask.py`) write nothing. Writers that touch other
columns only (datasource cleanup, detach-skill, clone_count, usage and reaction counts, marketplace
status, skill attach) leave the rows as they were, ids included.
"""

# ruff: noqa: F811  (the `pg_engine` fixture is imported from mcp_rows_pg_support)

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from codemie.core.models import AssistantChatRequest
from codemie.repository.skill_repository import SkillRepository
from codemie.rest_api.models.assistant import (
    Assistant,
    AssistantConfiguration,
    AssistantRequest,
    Context,
    ContextType,
    MCPServerDetails,
)
from codemie.rest_api.routers.assistant import _ask, _sub_assistants, management
from codemie.rest_api.security.user import User
from codemie.service.assistant import assistant_version_service, datasource_cleanup
from codemie.service.assistant.assistant_repository import AssistantRepository
from codemie.service.assistant.assistant_version_service import AssistantVersionService
from codemie.service.marketplace_management.entity_adapter import AssistantAdapter
from tests.codemie.rest_api.models.mcp_rows_pg_support import (
    LIVE,
    LIVE_2,
    Statements,
    as_rows,
    assistant_row_ids,
    assistant_rows,
    count_rows,
    entry,
    pg_engine,  # noqa: F401 - fixture
    requires_pg,
    submitted,
)

pytestmark = requires_pg

USER = User(id="u1", username="u1", name="User One")


def _saved(entries=None, **fields) -> Assistant:
    assistant = Assistant(
        name=fields.pop("name", "a"),
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4o",
        project=fields.pop("project", "demo"),
        mcp_servers=submitted() if entries is None else entries,
        **fields,
    )
    assistant.save()
    return assistant


def _load(assistant_id: str) -> Assistant:
    return Assistant.get_by_id(assistant_id)


@pytest.fixture
def quiet_side_effects(monkeypatch):
    """Side writers of the create/update flows that other tables or services own."""
    monkeypatch.setattr(management, "_track_assistant_management_metric", MagicMock())
    monkeypatch.setattr(management.GuardrailService, "sync_guardrail_assignments_for_entity", MagicMock())


# --- writers of the list ----------------------------------------------------------------------


def test_create_from_request_stores_the_submitted_list(pg_engine, quiet_side_effects):
    request = AssistantRequest(
        name="a", description="d", system_prompt="p", project="demo", llm_model_type="gpt-4o", mcp_servers=submitted()
    )

    assistant = management._build_assistant_from_create_request(request, USER)
    management._save_new_assistant(assistant, request, USER)

    assert assistant_rows(pg_engine, assistant.id) == as_rows(submitted())
    assert [s.name for s in _load(assistant.id).mcp_servers] == [e["name"] for e in submitted()]
    snapshot = AssistantConfiguration.get_current_version(assistant.id)
    assert [s.name for s in snapshot.mcp_servers] == [e["name"] for e in submitted()]


def test_clone_stores_a_copy_and_leaves_the_source_rows(pg_engine, quiet_side_effects):
    source = _saved()
    before = assistant_row_ids(pg_engine, source.id)
    dump = _load(source.id).model_dump(exclude={"id", "slug", "created_by", "date", "update_date"})
    request = AssistantRequest(**{k: v for k, v in dump.items() if k in AssistantRequest.model_fields})
    request.source_assistant_id = source.id

    clone = management._build_assistant_from_create_request(request, USER)
    management._save_new_assistant(clone, request, USER)

    assert assistant_rows(pg_engine, clone.id) == as_rows(submitted())
    assert assistant_row_ids(pg_engine, source.id) == before
    assert {r[0] for r in assistant_row_ids(pg_engine, clone.id)}.isdisjoint({r[0] for r in before})
    assert _load(source.id).clone_count == 1


def test_import_of_an_exported_assistant_stores_the_list(pg_engine):
    exported = _load(_saved(name="exported").id).model_dump(mode="json", exclude={"id", "slug"})

    imported = Assistant(**exported)
    imported.save()

    assert assistant_rows(pg_engine, imported.id) == as_rows(submitted())


def test_owner_update_with_new_version_stores_the_new_list(pg_engine):
    assistant = _saved([entry("old", LIVE)])
    new_list = [entry("first", LIVE_2), *submitted()]
    request = AssistantRequest(
        name="a", description="d", system_prompt="p", project="demo", llm_model_type="gpt-4o", mcp_servers=new_list
    )

    loaded = _load(assistant.id)
    AssistantRepository.update(loaded, request, USER)  # update(), then the version's second update()
    loaded.update()  # the router's extra save after the datasource filter

    assert assistant_rows(pg_engine, assistant.id) == as_rows(new_list)
    assert AssistantConfiguration.get_latest_version_number(assistant.id) == 1


def test_owner_update_without_mcp_change_keeps_row_ids(pg_engine):
    assistant = _saved()
    before = assistant_row_ids(pg_engine, assistant.id)
    request = AssistantRequest(
        name="renamed",
        description="d",
        system_prompt="p",
        project="demo",
        llm_model_type="gpt-4o",
        mcp_servers=submitted(),
    )

    AssistantRepository.update(_load(assistant.id), request, USER)

    assert assistant_row_ids(pg_engine, assistant.id) == before
    assert _load(assistant.id).name == "renamed"


def test_rollback_writes_the_snapshot_list_with_the_live_assistant(pg_engine, monkeypatch):
    assistant = _saved([entry("v2", LIVE)], version_count=2)
    AssistantConfiguration(
        assistant_id=assistant.id,
        version_number=1,
        description="v1",
        system_prompt="v1 prompt",
        mcp_servers=[MCPServerDetails(**e) for e in submitted()],
    ).save()
    monkeypatch.setattr(
        assistant_version_service.MCPAccessControlService,
        "restore_mcp_servers",
        classmethod(lambda cls, servers: (list(servers), [])),
    )

    AssistantVersionService.rollback_to_version(_load(assistant.id), 1, USER)

    assert assistant_rows(pg_engine, assistant.id) == as_rows(submitted())
    assert _load(assistant.id).system_prompt == "v1 prompt"


def test_sub_assistant_publish_stores_the_settings_list(pg_engine, monkeypatch):
    parent = _saved([])
    sub = _saved([entry("old", LIVE)], name="sub")
    monkeypatch.setattr(_sub_assistants, "_track_assistant_management_metric", MagicMock())
    settings = MagicMock(
        is_global=True, toolkits=None, categories=None, mcp_servers=[MCPServerDetails(**e) for e in submitted()]
    )

    _sub_assistants._publish_single_sub_assistant(
        sub.id, _load(sub.id), {sub.id: settings}, parent, USER, False, False, None
    )

    assert assistant_rows(pg_engine, sub.id) == as_rows(submitted())
    assert _load(sub.id).is_global is True


def test_delete_cascades_the_rows(pg_engine, monkeypatch):
    assistant = _saved()
    other = _saved(name="other")
    monkeypatch.setattr(
        "codemie.service.settings.scheduler_settings_service.SchedulerSettingsService.delete_integrations_by_resource",
        MagicMock(return_value=0),
    )
    monkeypatch.setattr(
        "codemie.rest_api.models.settings.Settings.prune_ms_teams_assistant_id", MagicMock(return_value=0)
    )
    monkeypatch.setattr(
        "codemie.rest_api.models.assistant.GuardrailService.remove_guardrail_assignments_for_entity", MagicMock()
    )
    monkeypatch.setattr(Assistant, "_purge_marketplace_moderation_data", staticmethod(lambda assistant_id: None))

    Assistant.delete_assistant(assistant.id)

    assert assistant_rows(pg_engine, assistant.id) == []
    assert assistant_rows(pg_engine, other.id) == as_rows(submitted())


def test_row_failure_fails_the_update(pg_engine):
    assistant = _saved([entry("old", LIVE)])
    loaded = _load(assistant.id)
    loaded.description = "changed"
    loaded.mcp_servers = [entry("bad", LIVE)]
    loaded.mcp_server_rows[0].name = None  # NOT NULL column: the row insert fails

    with pytest.raises(IntegrityError):
        loaded.update(validate=False)  # reach the database, which rejects the row

    assert assistant_rows(pg_engine, assistant.id) == as_rows([entry("old", LIVE)])
    assert _load(assistant.id).description == "d"


# --- copies that are never added write nothing -------------------------------------------------


def test_apply_version_to_assistant_writes_nothing(pg_engine):
    assistant = _saved([entry("live", LIVE)], version_count=2)
    AssistantConfiguration(
        assistant_id=assistant.id, version_number=1, description="v1", system_prompt="v1", mcp_servers=submitted()
    ).save()
    before = assistant_row_ids(pg_engine, assistant.id)

    with Statements(pg_engine) as statements:
        copy = AssistantVersionService.apply_version_to_assistant(_load(assistant.id), 1)

    assert [s.name for s in copy.mcp_servers] == [e["name"] for e in submitted()]
    assert statements.writes == []
    assert assistant_row_ids(pg_engine, assistant.id) == before


def test_chat_copy_with_skill_ids_writes_nothing(pg_engine):
    assistant = _saved()
    before = assistant_row_ids(pg_engine, assistant.id)
    request = AssistantChatRequest(text="hi", skill_ids=["skill-1"])

    with Statements(pg_engine) as statements:
        copy = _ask._prepare_assistant_for_execution(_load(assistant.id), request, USER)

    assert copy.skill_ids == ["skill-1"]
    assert [s.name for s in copy.mcp_servers] == [e["name"] for e in submitted()]
    assert statements.writes == []
    assert assistant_row_ids(pg_engine, assistant.id) == before


def test_pinned_version_chat_copy_writes_nothing_even_inside_an_open_session(pg_engine):
    assistant = _saved([entry("live", LIVE)], version_count=2)
    AssistantConfiguration(
        assistant_id=assistant.id, version_number=1, description="v1", system_prompt="v1", mcp_servers=submitted()
    ).save()
    before = assistant_row_ids(pg_engine, assistant.id)

    with Session(pg_engine) as session, Statements(pg_engine) as statements:
        live = session.exec(select(Assistant).where(Assistant.id == assistant.id)).one()
        AssistantVersionService.apply_version_to_assistant(live, 1)
        session.commit()

    assert statements.row_writes == []
    assert assistant_row_ids(pg_engine, assistant.id) == before


# --- writers of other columns leave the rows ---------------------------------------------------


def _unchanged(pg_engine, assistant_id: str, write) -> None:
    before = assistant_row_ids(pg_engine, assistant_id)
    with Statements(pg_engine) as statements:
        write()
    assert statements.row_writes == []
    assert assistant_row_ids(pg_engine, assistant_id) == before


def test_datasource_cleanup_leaves_rows(pg_engine, monkeypatch):
    ctx = Context(context_type=ContextType.KNOWLEDGE_BASE, name="repo")
    assistant = _saved(context=[ctx])
    monkeypatch.setattr(datasource_cleanup, "_same_key_still_exists", lambda *a: False)
    monkeypatch.setattr(datasource_cleanup.Context, "index_info_type", classmethod(lambda cls, ds: ctx.context_type))
    datasource = MagicMock(project_name="demo", repo_name="repo")

    _unchanged(pg_engine, assistant.id, lambda: datasource_cleanup.detach_datasource_from_assistants(datasource))

    assert _load(assistant.id).context == []


def test_detach_skill_leaves_rows(pg_engine):
    assistant = _saved(skill_ids=["skill-1", "skill-2"])

    _unchanged(pg_engine, assistant.id, lambda: SkillRepository.remove_skill_from_all_assistants("skill-1"))

    assert _load(assistant.id).skill_ids == ["skill-2"]


def test_clone_count_leaves_rows(pg_engine):
    assistant = _saved()

    _unchanged(pg_engine, assistant.id, lambda: AssistantRepository.update_clone_count(assistant.id))


def test_usage_and_reaction_counts_leave_rows(pg_engine):
    assistant = _saved()

    _unchanged(pg_engine, assistant.id, lambda: AssistantRepository.increment_usage_count(assistant))
    _unchanged(pg_engine, assistant.id, lambda: AssistantRepository.update_reaction_counts(assistant, 2, 1))

    assert _load(assistant.id).unique_likes_count == 2


def test_marketplace_status_and_plain_update_leave_rows(pg_engine):
    from codemie.service.marketplace_management.models import MarketplaceStatus

    assistant = _saved()

    _unchanged(
        pg_engine,
        assistant.id,
        lambda: AssistantAdapter().mark_status(assistant.id, MarketplaceStatus.REJECTED, "admin"),
    )

    def touch():
        loaded = _load(assistant.id)
        loaded.refresh_marketplace_columns_from_db()
        loaded.is_global = True
        loaded.update(validate=False)

    _unchanged(pg_engine, assistant.id, touch)


def test_unsaved_copy_is_never_counted(pg_engine):
    Assistant(name="x", description="d", system_prompt="p", mcp_servers=submitted())

    assert count_rows(pg_engine, "assistant_mcp_servers") == 0
