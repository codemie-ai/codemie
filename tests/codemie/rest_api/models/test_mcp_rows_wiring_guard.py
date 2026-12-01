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

"""Guard for the library coupling of the MCP rows wiring (EPMCDME-16490).

`attach_mcp_rows` depends on SQLModel/SQLAlchemy internals (see the module docstring of `mcp_rows`). If an
upgrade of either library breaks one of these checks, revisit `attach_mcp_rows` before anything else.
"""

import pytest
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from codemie.rest_api.models import mcp_rows
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer, SkillMcpServer
from codemie.rest_api.models.skill import Skill

_ATTACHED = [(Assistant, AssistantMcpServer), (Skill, SkillMcpServer)]


@pytest.mark.parametrize("parent, row_cls", _ATTACHED)
def test_relationship_is_mapped_ordered_and_loaded_with_selectin(parent, row_cls):
    relationship = inspect(parent).relationships[mcp_rows.ROWS_ATTR]

    assert relationship.mapper.class_ is row_cls
    assert relationship.lazy == "selectin"
    assert relationship.passive_deletes is True
    assert "delete-orphan" in relationship.cascade


@pytest.mark.parametrize("parent, row_cls", _ATTACHED)
def test_sqlmodel_knows_the_relationship_so_setattr_does_not_reach_pydantic(parent, row_cls):
    assert mcp_rows.ROWS_ATTR in parent.__sqlmodel_relationships__


@pytest.mark.parametrize("parent, row_cls", _ATTACHED)
def test_init_accepts_mcp_servers_and_assignment_replaces_the_rows(parent, row_cls):
    kwargs = {"name": "n", "description": "d"}
    kwargs |= {"system_prompt": "p"} if parent is Assistant else {"content": "c"}

    obj = parent(**kwargs, mcp_servers=[{"name": "one"}])
    obj.mcp_servers = [{"name": "two"}, {"name": "three"}]

    assert [type(r) for r in obj.mcp_server_rows] == [row_cls, row_cls]
    assert [(r.position, r.name) for r in obj.mcp_server_rows] == [(0, "two"), (1, "three")]


def test_before_flush_listener_is_registered_on_every_session():
    assert event.contains(Session, "before_flush", mcp_rows._apply_row_hooks)


def test_both_models_are_attached_with_the_delete_rule():
    # The registry is process-global: test-only models (the spike) may be attached too, so check ours only.
    attachments = [mcp_rows._ATTACHMENTS[parent] for parent in (Assistant, Skill)]
    assert {a.parent_cls for a in attachments} == {Assistant, Skill}
    assert all(a.on_flush is mcp_rows.apply_delete_rule for a in attachments)
