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

"""The `mcp_config_ids` filter on the MCP row tables, against Postgres (EPMCDME-16490).

Structure ported from EPMCDME-15629 (filter-equals-badge-count parity, search and total checks),
rewritten for the row tables. The filter is a correlated EXISTS semi-join with the shared
"uses this entry" predicate (custom copies included): it only narrows what the list already shows, it never adds an asset the viewer could not see.
"""

# ruff: noqa: F811  (the `pg_engine` fixture is imported from mcp_rows_pg_support)

from __future__ import annotations

import uuid

from sqlmodel import Session

from codemie.repository.skill_repository import SkillRepository
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.skill import SkillVisibility
from codemie.rest_api.security.user import User
from codemie.service.assistant.assistant_repository import AssistantRepository, AssistantScope
from tests.codemie.rest_api.models.mcp_rows_pg_support import (
    LIVE,
    LIVE_2,
    add_config,
    entry,
    pg_engine,  # noqa: F401 - fixture
    requires_pg,
)

pytestmark = requires_pg


def _user(user_id: str, projects: list[str]) -> User:
    user = User(id=user_id, project_names=projects)
    user.is_admin = False
    return user


VIEWER = _user("viewer", ["proj-a"])


def _add_assistant(entries=(), *, name="assistant", creator="owner", project="proj-a", shared=False, is_global=False):
    assistant = Assistant(
        name=name,
        description="d",
        system_prompt="p",
        llm_model_type="gpt-4o",
        project=project,
        creator=creator,
        shared=shared,
        is_global=is_global,
        mcp_servers=list(entries),
    )
    assistant.save()
    return assistant.id


def _visible_assistant(entries, **kwargs):
    return _add_assistant(entries, shared=True, **kwargs)


def _add_skill(entries=(), *, name=None, creator="owner", project="proj-a", visibility=SkillVisibility.PROJECT):
    return SkillRepository.create(
        {
            "name": name or f"skill-{uuid.uuid4().hex[:8]}",
            "description": "d",
            "content": "c",
            "project": project,
            "visibility": visibility,
            "created_by": {"id": creator, "name": creator, "username": creator},
            "mcp_servers": list(entries),
        }
    ).id


def _assistants(filters, *, scope=AssistantScope.VISIBLE_TO_USER, user=VIEWER, per_page=50):
    result = AssistantRepository().query(user=user, scope=scope, filters=filters, page=0, per_page=per_page)
    return {a.id for a in result["data"]}, result["pagination"]["total"]


def _skills(ids, *, search=None, per_page=50, page=0, user=VIEWER):
    result = SkillRepository.list_accessible_to_user(
        user.id, user.project_names, mcp_config_ids=ids, search_query=search, per_page=per_page, page=page
    )
    return {s.id for s in result.skills}, result.total


def test_assistant_filter_keeps_assistants_using_any_id(pg_engine):
    a = _visible_assistant([entry("a", LIVE)])
    b = _visible_assistant([entry("b", LIVE_2)])
    _visible_assistant([])
    _visible_assistant([entry("off", LIVE, enabled=False)])
    copy = _visible_assistant([entry("copy", LIVE, custom=True, config={"command": "uvx"})])
    _visible_assistant([entry("copy-off", LIVE, custom=True, enabled=False, config={"command": "uvx"})])
    _visible_assistant([entry("bare", None, command="npx")])

    assert _assistants({"mcp_config_ids": [LIVE]}) == ({a, copy}, 2)
    assert _assistants({"mcp_config_ids": [LIVE, LIVE_2]}) == ({a, b, copy}, 3)


def test_assistant_with_two_rows_for_the_config_is_listed_once(pg_engine):
    a = _visible_assistant([entry("one", LIVE), entry("two", LIVE)])

    assert _assistants({"mcp_config_ids": [LIVE, LIVE_2]}) == ({a}, 1)


def test_assistant_unknown_id_is_empty(pg_engine):
    _visible_assistant([entry("a", LIVE)])

    assert _assistants({"mcp_config_ids": ["no-such-config"]}) == (set(), 0)


def test_assistant_empty_list_is_no_filter(pg_engine):
    a = _visible_assistant([entry("a", LIVE)])
    b = _visible_assistant([])

    assert _assistants({"mcp_config_ids": []}) == ({a, b}, 2)


def test_assistant_none_or_absent_is_no_filter(pg_engine):
    a = _visible_assistant([entry("a", LIVE)])
    b = _visible_assistant([])

    assert _assistants({"mcp_config_ids": None}) == ({a, b}, 2)
    assert _assistants({"other": None}) == ({a, b}, 2)


def test_assistant_filter_never_widens_visibility(pg_engine):
    mine = _add_assistant([entry("a", LIVE)], creator="viewer")
    _add_assistant([entry("a", LIVE)], creator="other", shared=False)  # someone else's private
    _add_assistant([entry("a", LIVE)], creator="other", project="proj-b", shared=True)  # other project

    assert _assistants({"mcp_config_ids": [LIVE]}) == ({mine}, 1)
    assert _assistants({"mcp_config_ids": [LIVE]}, scope=AssistantScope.CREATED_BY_USER) == ({mine}, 1)
    assert _assistants({"mcp_config_ids": [LIVE]}, user=_user("stranger", ["proj-z"])) == (set(), 0)


def test_assistant_filter_combines_with_search_and_other_filters_with_consistent_totals(pg_engine):
    jira = _visible_assistant([entry("a", LIVE)], name="jira helper")
    _visible_assistant([entry("a", LIVE)], name="docs helper")
    _visible_assistant([], name="jira other")

    assert _assistants({"mcp_config_ids": [LIVE], "search": "jira"}) == ({jira}, 1)

    ids, total = _assistants({"mcp_config_ids": [LIVE], "project": "proj-a"}, per_page=1)
    assert len(ids) == 1 and total == 2


def test_assistant_project_with_marketplace_scope_keeps_the_filter_on_both_branches(pg_engine):
    local = _visible_assistant([entry("a", LIVE)])
    _visible_assistant([])
    market = _add_assistant([entry("m", LIVE)], creator="other", project="proj-b", shared=True, is_global=True)
    _add_assistant([], creator="other", project="proj-b", shared=True, is_global=True)

    ids, total = _assistants(
        {"mcp_config_ids": [LIVE], "project": "proj-a"}, scope=AssistantScope.PROJECT_WITH_MARKETPLACE
    )

    assert (ids, total) == ({local, market}, 2)


def test_skill_filter_keeps_skills_using_any_id(pg_engine):
    a = _add_skill([entry("a", LIVE)])
    b = _add_skill([entry("b", LIVE_2)])
    _add_skill([])
    _add_skill([entry("off", LIVE, enabled=False)])
    copy = _add_skill([entry("copy", LIVE, custom=True, config={"command": "uvx"})])
    _add_skill([entry("copy-off", LIVE, custom=True, enabled=False, config={"command": "uvx"})])
    _add_skill([entry("bare", None, command="npx")])

    assert _skills([LIVE]) == ({a, copy}, 2)
    assert _skills([LIVE, LIVE_2]) == ({a, b, copy}, 3)
    assert _skills(["no-such-config"]) == (set(), 0)


def test_skill_empty_list_is_no_filter(pg_engine):
    a = _add_skill([entry("a", LIVE)])
    b = _add_skill([])

    assert _skills([]) == ({a, b}, 2)


def test_skill_with_two_rows_for_the_config_is_listed_once(pg_engine):
    a = _add_skill([entry("one", LIVE), entry("two", LIVE)])

    assert _skills([LIVE]) == ({a}, 1)


def test_skill_none_is_no_filter(pg_engine):
    a = _add_skill([entry("a", LIVE)])
    b = _add_skill([])

    assert _skills(None) == ({a, b}, 2)


def test_skill_filter_never_widens_visibility(pg_engine):
    mine = _add_skill([entry("a", LIVE)], creator="viewer", visibility=SkillVisibility.PRIVATE)
    public = _add_skill([entry("a", LIVE)], creator="other", project="proj-x", visibility=SkillVisibility.PUBLIC)
    _add_skill([entry("a", LIVE)], creator="other", visibility=SkillVisibility.PRIVATE)  # someone else's private
    _add_skill([entry("a", LIVE)], creator="other", project="proj-b", visibility=SkillVisibility.PROJECT)

    assert _skills([LIVE]) == ({mine, public}, 2)
    assert _skills([LIVE], user=_user("stranger", ["proj-z"])) == ({public}, 1)
    assert _skills(None, user=_user("stranger", ["proj-z"]))[0] >= {public}


def test_skill_filter_combines_with_search_and_paging_with_consistent_totals(pg_engine):
    jira = _add_skill([entry("a", LIVE)], name="jira skill")
    _add_skill([entry("a", LIVE)], name="docs skill")
    _add_skill([], name="jira other")

    assert _skills([LIVE], search="jira") == ({jira}, 1)

    ids, total = _skills([LIVE], per_page=1)
    assert len(ids) == 1 and total == 2
    second_ids, second_total = _skills([LIVE], per_page=1, page=1)
    assert len(second_ids) == 1 and second_total == 2 and second_ids != ids


def test_filter_result_equals_the_badge_count(pg_engine):
    """Everything is visible to the viewer, so the filtered total must equal the config's usage count."""
    add_config(pg_engine, "cfg-unused")
    for entries in (
        [entry("link", LIVE)],
        [entry("a", LIVE), entry("b", LIVE)],
        [entry("off", LIVE, enabled=False)],
        [entry("copy", LIVE, custom=True, config={"command": "uvx"})],
        [entry("other", LIVE_2)],
        [],
    ):
        _visible_assistant(entries)
        _add_skill(entries)

    ids = [LIVE, LIVE_2, "cfg-unused"]
    with Session(pg_engine) as session:
        assistant_counts = AssistantRepository().count_linked_by_mcp_config(session, ids)
        skill_counts = SkillRepository.count_linked_by_mcp_config(session, ids)

    for config_id in ids:
        assert _assistants({"mcp_config_ids": [config_id]})[1] == assistant_counts[config_id]
        assert _skills([config_id])[1] == skill_counts[config_id]
    assert (assistant_counts[LIVE], skill_counts[LIVE]) == (3, 3)
