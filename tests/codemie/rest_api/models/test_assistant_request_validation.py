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

import pytest
from pydantic import ValidationError

from codemie.rest_api.a2a.types import AgentCard, AgentCapabilities, AgentInterface, AgentSkill
from codemie.rest_api.models.assistant import AssistantRequest, AssistantType


def test_codemie_type_validation():
    # Test valid Codemie type with required fields
    valid_request = AssistantRequest(
        name="Test Assistant",
        description="Test Description",
        system_prompt="Test System Prompt",
        llm_model_type="gpt-4",
        type=AssistantType.CODEMIE,
    )
    assert valid_request.type == AssistantType.CODEMIE
    assert valid_request.system_prompt == "Test System Prompt"
    assert valid_request.llm_model_type == "gpt-4"

    # Test invalid Codemie type without system_prompt
    with pytest.raises(ValueError, match="system_prompt is required when type is Codemie"):
        AssistantRequest(
            name="Test Assistant",
            description="Test Description",
            llm_model_type="gpt-4",
            type=AssistantType.CODEMIE,
        )

    # Test invalid Codemie type without llm_model_type
    with pytest.raises(ValueError, match="llm_model_type is required when type is Codemie"):
        AssistantRequest(
            name="Test Assistant",
            description="Test Description",
            system_prompt="Test System Prompt",
            type=AssistantType.CODEMIE,
        )


def test_a2a_type_validation():
    # Create a valid agent card
    agent_card = AgentCard(
        name="Test Agent",
        description="Test Agent Description",
        supportedInterfaces=[AgentInterface(url="https://example.com/agent", protocolBinding="JSONRPC")],
        version="1.0",
        capabilities=AgentCapabilities(streaming=True),
        skills=[
            AgentSkill(
                id="skill1",
                name="Test Skill",
                description="Test Skill Description",
            )
        ],
    )

    # Test valid A2A type with required fields
    valid_request = AssistantRequest(
        name="Test Assistant",
        type=AssistantType.A2A,
        agent_card=agent_card,
    )
    assert valid_request.type == AssistantType.A2A
    assert valid_request.agent_card == agent_card
    assert valid_request.system_prompt == ""
    assert valid_request.description == "Test Agent Description"


def test_auto_set_type_from_agent_card():
    # Create a valid agent card
    agent_card = AgentCard(
        name="Test Agent",
        description="Test Agent Description",
        supportedInterfaces=[AgentInterface(url="https://example.com/agent", protocolBinding="JSONRPC")],
        version="1.0",
        capabilities=AgentCapabilities(streaming=True),
        skills=[
            AgentSkill(
                id="skill1",
                name="Test Skill",
                description="Test Skill Description",
            )
        ],
    )

    # Test that type is automatically set to A2A when agent_card is provided
    request = AssistantRequest(
        name="Test Assistant",
        agent_card=agent_card,
    )
    assert request.type == AssistantType.A2A
    assert request.agent_card == agent_card
    assert request.system_prompt == ""
    assert request.description == "Test Agent Description"

    # Test that providing both agent_card and explicit type=CODEMIE still sets type to A2A
    request = AssistantRequest(
        name="Test Assistant",
        type=AssistantType.CODEMIE,  # This will be overridden
        agent_card=agent_card,
        system_prompt="This will be overridden",
        description="This will be overridden",
    )
    assert request.type == AssistantType.A2A
    assert request.agent_card == agent_card
    assert request.system_prompt == ""
    assert request.description == "Test Agent Description"


@pytest.mark.parametrize("value", [None, 1, 100, 30000])
def test_tools_tokens_size_limit_accepts_none_and_positive_integers(value):
    request = AssistantRequest(
        name="Test Assistant",
        system_prompt="Test System Prompt",
        llm_model_type="gpt-4",
        tools_tokens_size_limit=value,
    )
    assert request.tools_tokens_size_limit == value


def test_tools_tokens_size_limit_defaults_to_none():
    request = AssistantRequest(
        name="Test Assistant",
        system_prompt="Test System Prompt",
        llm_model_type="gpt-4",
    )
    assert request.tools_tokens_size_limit is None


@pytest.mark.parametrize("value", [0, -1, -100])
def test_tools_tokens_size_limit_rejects_non_positive(value):
    with pytest.raises(ValidationError):
        AssistantRequest(
            name="Test Assistant",
            system_prompt="Test System Prompt",
            llm_model_type="gpt-4",
            tools_tokens_size_limit=value,
        )


# --- Type derivation (EPMCDME-17754) ---

from fastapi.exceptions import RequestValidationError  # noqa: E402

from codemie.rest_api.models.assistant import Assistant, derive_assistant_type  # noqa: E402


def _stored_assistant(**overrides) -> Assistant:
    data = {
        "id": "a-1",
        "name": "Plain",
        "description": "d",
        "system_prompt": "p",
        "llm_model_type": "gpt-4",
        "type": AssistantType.CODEMIE,
    }
    data.update(overrides)
    return Assistant(**data)


def test_request_without_explicit_type_defers_codemie_requirement():
    # The shared validator cannot tell create from update; the create route and the merged row enforce it.
    request = AssistantRequest.model_validate({"name": "Plain"})

    assert request.type == AssistantType.CODEMIE


def test_create_route_requires_system_prompt_without_explicit_type():
    from codemie.rest_api.routers.assistant.management import create_assistant

    request = AssistantRequest.model_validate({"name": "Plain", "llm_model_type": "gpt-4"})

    with pytest.raises(RequestValidationError, match="system_prompt is required when type is Codemie"):
        create_assistant(request, user=None)


def test_create_route_requires_llm_model_type_without_explicit_type():
    from codemie.rest_api.routers.assistant.management import create_assistant

    request = AssistantRequest.model_validate({"name": "Plain", "system_prompt": "p"})

    with pytest.raises(RequestValidationError, match="llm_model_type is required when type is Codemie"):
        create_assistant(request, user=None)


def test_merged_codemie_row_without_llm_model_type_is_refused():
    assistant = _stored_assistant(llm_model_type=None)

    with pytest.raises(ValueError, match="llm_model_type is required when type is Codemie"):
        assistant._map_assistant_request(AssistantRequest.model_validate({"name": "Plain"}))


def test_derive_keeps_type_without_markers():
    assistant = _stored_assistant()

    derive_assistant_type(assistant, None)

    assert assistant.type == AssistantType.CODEMIE


def test_bedrock_request_type_unchanged():
    request = AssistantRequest.model_validate(
        {
            "name": "B",
            "bedrock": {
                "bedrock_agent_id": "ag",
                "bedrock_agent_alias_id": "al",
                "bedrock_agent_name": "n",
                "bedrock_agent_version": "1",
                "bedrock_aws_settings_id": "s",
            },
        }
    )

    assert request.type == AssistantType.BEDROCK_AGENT
