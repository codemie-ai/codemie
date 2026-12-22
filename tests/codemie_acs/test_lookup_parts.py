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

from codemie.clients.postgres import get_session
from codemie.core.models import Application
from codemie.rest_api.models.assistant import Assistant
from codemie_acs.service.registry import registration_for
from codemie_acs.vocabulary import ObjectType
from tests.codemie_acs.router_routes import route_forms

PROJECT = "lookup-project"
ASSISTANT_ID = "lookup-assistant"
DISPLAY_NAME = "Lookup Project"
SERVERS = [
    {"name": "first", "enabled": True, "use_custom_config": False, "mcp_config_id": None, "command": "npx"},
    {"name": "second", "enabled": False, "use_custom_config": False, "mcp_config_id": None, "command": "uvx"},
]
GOVERNED_ROWS = {ObjectType.ASSISTANT: (Assistant, "assistant_id")}


@pytest.fixture
def assistant_id() -> str:
    with get_session() as session:
        session.add(Application(id=PROJECT, name=PROJECT, display_name=DISPLAY_NAME))
        assistant = Assistant(
            id=ASSISTANT_ID,
            name="lookup",
            description="d",
            system_prompt="p",
            project=PROJECT,
            mcp_servers=SERVERS,
        )
        session.add(assistant)
        session.commit()
        return assistant.id


def test_assistant_get_by_id_without_a_row_raises_key_error(assistant_id):
    with pytest.raises(KeyError):
        Assistant.get_by_id("missing")


def test_every_type_with_a_route_form_has_a_lookup_parity_case():
    assert set(GOVERNED_ROWS) == {registration_for(form.model).type for _, _, form in route_forms()}


@pytest.mark.parametrize("target_type", sorted(GOVERNED_ROWS))
def test_get_by_id_and_the_lookup_parts_read_the_same_object(target_type, request):
    model, row_fixture = GOVERNED_ROWS[target_type]
    id_ = request.getfixturevalue(row_fixture)

    with get_session() as session:
        looked_up = model.lookup_row(session.exec(model.lookup_select(id_)).first())
    found = model.get_by_id(id_)

    assert looked_up.model_dump() == found.model_dump()
    assert looked_up.display_name == found.display_name
    assert [server.model_dump() for server in looked_up.mcp_servers] == [
        server.model_dump() for server in found.mcp_servers
    ]
