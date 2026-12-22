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

"""Handler wiring for inline MCP secrets on the assistant detail routes (by id and by slug).

The helpers behind the handlers are real here; only the enrichment collaborators and the persistence
boundary are faked. A non-owner reads a global assistant whose sub-assistant holds the secrets.
"""

import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.encoders import jsonable_encoder

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.assistant import (
    Assistant,
    AssistantConfiguration,
    AssistantRequest,
    MCPServerDetails,
    PromptVariable,
    VirtualAssistantChatRequest,
)
from codemie.rest_api.routers.assistant.catalog import (
    _enrich_nested_assistants,
    get_assistant_by_id,
    get_assistant_by_slug,
    index_assistants,
)
from codemie.rest_api.routers.assistant import execution
from codemie.rest_api.routers.assistant.management import create_assistant, update_assistant
from codemie.rest_api.security.user import User
from codemie_acs.api import AcsMode, ObjectDecision
from codemie_acs.testing import seam_list_access
from codemie_acs.vocabulary import Verb
from tests.codemie.rest_api.router_guards.guarded_app import load_guarded_app_dump

MASK = "********"
CATALOG = "codemie.rest_api.routers.assistant.catalog"
MANAGEMENT = "codemie.rest_api.routers.assistant.management"
PARENT_TOKEN = "parent-token-value"
PARENT_HEADER = "Bearer parent-header-value"
NESTED_TOKEN = "nested-token-value"
NESTED_ENV = "nested-env-value"
PARENT_VARIABLE = "parent-variable-value"


def _server(name: str, token: str, header: str | None = None, env: str | None = None) -> MCPServerDetails:
    return MCPServerDetails.model_validate(
        {
            "name": name,
            "config": {
                "url": "https://mcp.example.com/sse",
                "headers": {"Authorization": header} if header else {},
                "env": {"API_KEY": env} if env else {},
                "auth_token": token,
            },
        }
    )


def _assistant(assistant_id: str, slug: str, **overrides) -> Assistant:
    values = {
        "id": assistant_id,
        "name": f"Assistant {assistant_id}",
        "description": "Test Description",
        "project": "demo",
        "system_prompt": "Test Prompt",
        "slug": slug,
        "is_global": True,
        "created_by": CreatedByUser(id="owner-1", username="owner", name="Owner"),
    }
    values.update(overrides)
    return Assistant(**values)


def _parent() -> Assistant:
    return _assistant(
        "parent-1",
        "parent",
        assistant_ids=["nested-1"],
        mcp_servers=[_server("parent-mcp", PARENT_TOKEN, header=PARENT_HEADER)],
        prompt_variables=[PromptVariable(key="parent_key", default_value=PARENT_VARIABLE, is_sensitive=True)],
    )


def _nested() -> Assistant:
    return _assistant(
        "nested-1",
        "nested",
        mcp_servers=[_server("nested-mcp", NESTED_TOKEN, env=NESTED_ENV)],
    )


def _non_owner() -> MagicMock:
    user = MagicMock(spec=User)
    user.id = "reader-1"
    user.username = "reader"
    user.name = "Reader"
    user.client_access_token = None
    user.is_external_user = False
    user.is_admin = False
    user.project_names = []
    user.admin_project_names = []
    return user


@pytest.fixture
def nested_assistant():
    return _nested()


@pytest.fixture
def detail_collaborators(nested_assistant):
    with ExitStack() as stack:
        for collaborator in (
            patch(f"{CATALOG}._validate_remote_entities_and_raise"),
            patch(f"{CATALOG}.ToolsInfoService.get_tools_info", return_value=[]),
            patch(f"{CATALOG}.Assistant.get_by_ids", return_value=[nested_assistant]),
            patch(f"{CATALOG}._get_categories_data"),
            patch(f"{CATALOG}.AssistantRepository"),
            patch(f"{CATALOG}.GuardrailService.get_entity_guardrail_assignments", return_value=[]),
            patch(
                "codemie.service.llm.model_availability_service.Application.get_by_id",
                side_effect=KeyError("not found"),
            ),
            patch(
                "codemie.service.llm.model_availability_service.customer_config",
                is_feature_enabled=MagicMock(return_value=True),
            ),
            patch(
                "codemie.service.llm.model_availability_service.UserModelOverride.get_by_fields",
                return_value=None,
            ),
        ):
            stack.enter_context(collaborator)
        yield


def _read_by_id(stored: Assistant) -> dict:
    access = ObjectDecision(
        object=stored, found=True, verbs=frozenset({Verb.VIEW, Verb.USE}), allowed=True, mode=AcsMode.LEGACY
    )
    response = get_assistant_by_id(request=MagicMock(), assistant_id=stored.id, access=access, user=_non_owner())
    return json.loads(response.body)


def _read_by_slug(stored: Assistant) -> dict:
    with (
        patch(f"{CATALOG}._get_assistant_by_slug_or_raise", return_value=stored),
        patch(f"{CATALOG}.Ability", return_value=MagicMock(list=MagicMock(return_value=[]))),
        patch(f"{CATALOG}.check_user_can_access_assistant"),
    ):
        response = get_assistant_by_slug(
            request=MagicMock(), assistant_slug=stored.slug, user=_non_owner(), project=stored.project
        )
    return json.loads(response.body)


def test_enriched_parent_serializes_nested_assistants_with_mcp_servers_and_no_prompt_variables(nested_assistant):
    parent = _parent()
    with patch(f"{CATALOG}.Assistant.get_by_ids", return_value=[nested_assistant]):
        _enrich_nested_assistants(parent, _non_owner(), tools_info=[])

    encoded = jsonable_encoder(parent)

    assert [entry["id"] for entry in encoded["nested_assistants"]] == ["nested-1"]
    nested = encoded["nested_assistants"][0]
    assert nested["mcp_servers"][0]["config"]["auth_token"] == NESTED_TOKEN
    assert nested["mcp_servers"][0]["config"]["env"] == {"API_KEY": NESTED_ENV}
    assert "prompt_variables" not in nested


@pytest.mark.parametrize("read", [_read_by_id, _read_by_slug], ids=["by_id", "by_slug"])
class TestDetailRoutesMaskSecrets:
    def test_parent_mcp_secrets_are_masked(self, detail_collaborators, read):
        body = read(_parent())

        config = body["mcp_servers"][0]["config"]
        assert config["auth_token"] == MASK
        assert config["headers"] == {"Authorization": MASK}

    def test_nested_mcp_secrets_are_masked(self, detail_collaborators, read):
        body = read(_parent())

        config = body["nested_assistants"][0]["mcp_servers"][0]["config"]
        assert config["auth_token"] == MASK
        assert config["env"] == {"API_KEY": MASK}

    def test_parent_sensitive_prompt_variables_are_masked(self, detail_collaborators, read):
        body = read(_parent())

        parent_variables = {variable["key"]: variable["default_value"] for variable in body["prompt_variables"]}
        assert parent_variables == {"parent_key": MASK}

    def test_no_secret_value_appears_anywhere_in_the_response(self, detail_collaborators, read):
        body = json.dumps(read(_parent()))

        for secret in (PARENT_TOKEN, PARENT_HEADER, NESTED_TOKEN, NESTED_ENV, PARENT_VARIABLE):
            assert secret not in body

    def test_loaded_entities_keep_their_real_values(self, detail_collaborators, nested_assistant, read):
        parent = _parent()

        read(parent)

        assert parent.mcp_servers[0].config.auth_token == PARENT_TOKEN
        assert parent.mcp_servers[0].config.headers == {"Authorization": PARENT_HEADER}
        assert parent.prompt_variables[0].default_value == PARENT_VARIABLE
        assert nested_assistant.mcp_servers[0].config.auth_token == NESTED_TOKEN
        assert nested_assistant.mcp_servers[0].config.env == {"API_KEY": NESTED_ENV}


def _list_entry(assistant_id: str, **fields) -> dict:
    return {"id": assistant_id, "name": f"Assistant {assistant_id}", **fields}


def _stored_list_entry(assistant_id: str, token: str, env: str) -> dict:
    server = _server(f"mcp-{assistant_id}", token, header=PARENT_HEADER, env=env)
    return _list_entry(assistant_id, mcp_servers=[jsonable_encoder(server)])


def _list_assistants(result, minimal_response: bool = False) -> dict:
    with patch(f"{CATALOG}.AssistantRepository") as repository:
        repository.return_value.query.return_value = result
        user = _non_owner()
        access = seam_list_access(user, Assistant, "assistant.list")
        response = index_assistants(access=access, user=user, minimal_response=minimal_response)
    return json.loads(response.body)


class TestListRouteMasksSecrets:
    def test_mcp_secrets_of_every_entry_are_masked(self):
        result = {
            "data": [
                _stored_list_entry("a-1", PARENT_TOKEN, NESTED_ENV),
                _stored_list_entry("a-2", NESTED_TOKEN, "e2"),
            ],
            "pagination": {"page": 0, "per_page": 12, "total": 2, "pages": 1},
        }

        body = _list_assistants(result)

        for entry in body["data"]:
            config = entry["mcp_servers"][0]["config"]
            assert config["auth_token"] == MASK
            assert config["headers"] == {"Authorization": MASK}
            assert config["env"] == {"API_KEY": MASK}
        assert body["pagination"] == result["pagination"]
        serialized = json.dumps(body)
        for secret in (PARENT_TOKEN, PARENT_HEADER, NESTED_TOKEN, NESTED_ENV):
            assert secret not in serialized

    def test_minimal_response_entries_are_unchanged(self):
        entries = [_list_entry("a-1", slug="one"), _list_entry("a-2", slug="two")]

        body = _list_assistants({"data": entries, "pagination": {}}, minimal_response=True)

        assert body["data"] == entries

    def test_prompt_variables_on_the_list_are_left_as_is(self):
        variables = [{"key": "k", "default_value": PARENT_VARIABLE, "is_sensitive": True}]
        entry = _list_entry("a-1", prompt_variables=variables)

        body = _list_assistants({"data": [entry], "pagination": {}})

        assert body["data"][0]["prompt_variables"] == variables

    @pytest.mark.parametrize(
        "result", [{"pagination": {}}, {"data": None}, {"data": []}], ids=["missing", "none", "empty"]
    )
    def test_absent_or_empty_data_is_tolerated(self, result):
        assert _list_assistants(result) == result


STORED_URL = "https://mcp.example.com/sse"
OTHER_URL = "https://attacker.example.com/sse"


def _masked_server(name: str, url: str = STORED_URL) -> MCPServerDetails:
    return MCPServerDetails.model_validate(
        {
            "name": name,
            "config": {"url": url, "headers": {"Authorization": MASK}, "env": {"API_KEY": MASK}, "auth_token": MASK},
        }
    )


def _update_request(servers: list[MCPServerDetails], **fields) -> AssistantRequest:
    values = {
        "name": "Stored",
        "description": "Test Description",
        "system_prompt": "Test Prompt",
        "project": "demo",
        "slug": "stored",
        "llm_model_type": "gpt-4o",
        "skip_integration_validation": True,
        "mcp_servers": servers,
    }
    values.update(fields)
    return AssistantRequest(**values)


def _stored_for_update(**overrides) -> Assistant:
    return _assistant(
        "assistant-1",
        "stored",
        name="Stored",
        is_global=False,
        llm_model_type="gpt-4o",
        mcp_servers=[_server("mcp", PARENT_TOKEN, header=PARENT_HEADER, env=NESTED_ENV)],
        **overrides,
    )


def _current_version(stored: Assistant) -> AssistantConfiguration:
    return AssistantConfiguration(
        assistant_id=stored.id,
        version_number=1,
        description=stored.description,
        system_prompt=stored.system_prompt,
        llm_model_type=stored.llm_model_type,
        mcp_servers=[server.model_copy(deep=True) for server in stored.mcp_servers],
    )


@pytest.fixture
def update_flow():
    """Run update_assistant through the real repository and compare service; only persistence is faked."""
    stored = _stored_for_update(marketplace_status="APPROVED")
    with ExitStack() as stack:
        mocks = {}
        for key, collaborator in (
            ("icon", patch(f"{MANAGEMENT}.AssistantIconService.localize_icon", return_value="local-icon")),
            (
                "new_version",
                patch("codemie.service.assistant.assistant_version_service.AssistantVersionService.create_new_version"),
            ),
            ("re_review", patch(f"{MANAGEMENT}._trigger_re_review")),
            ("save", patch.object(Assistant, "update")),
            ("repository", patch(f"{MANAGEMENT}.AssistantRepository")),
        ):
            mocks[key] = stack.enter_context(collaborator)
        for collaborator in (
            patch(f"{MANAGEMENT}.project_access_check"),
            patch(f"{MANAGEMENT}.check_user_can_access_assistant"),
            patch(f"{MANAGEMENT}._validate_remote_entities_and_raise"),
            patch(f"{MANAGEMENT}._validate_updated_assistant_models"),
            patch(f"{MANAGEMENT}.category_service"),
            patch(f"{MANAGEMENT}.GuardrailService.sync_guardrail_assignments_for_entity"),
            patch(f"{MANAGEMENT}._track_assistant_management_metric"),
            patch(f"{MANAGEMENT}.is_approval_gate_armed", return_value=True),
            patch(f"{MANAGEMENT}.get_assistant_by_id_or_raise", return_value=stored),
            patch.object(Assistant, "refresh_marketplace_columns_from_db"),
            patch.object(AssistantConfiguration, "get_current_version", return_value=_current_version(stored)),
        ):
            stack.enter_context(collaborator)
        mocks["repository"].return_value.update.side_effect = (
            lambda assistant, request, user: assistant.update_assistant(request, user)
        )
        mocks["stored"] = stored
        yield mocks


def _run_update(request: AssistantRequest) -> None:
    update_assistant("assistant-1", request, background_tasks=MagicMock(), user=_non_owner())


class TestUpdateRouteRestoresMaskedSecrets:
    def test_all_masked_save_with_unchanged_destination_keeps_stored_secrets_and_creates_no_version(self, update_flow):
        stored = update_flow["stored"]

        _run_update(_update_request([_masked_server("mcp")]))

        config = stored.mcp_servers[0].config
        assert config.auth_token == PARENT_TOKEN
        assert config.headers == {"Authorization": PARENT_HEADER}
        assert config.env == {"API_KEY": NESTED_ENV}
        update_flow["new_version"].assert_not_called()
        update_flow["re_review"].assert_not_called()

    def test_masked_secret_is_restored_when_the_request_carries_no_prompt_variables(self, update_flow):
        request = _update_request([_masked_server("mcp")])
        assert "prompt_variables" not in request.model_fields_set

        _run_update(request)

        assert update_flow["stored"].mcp_servers[0].config.auth_token == PARENT_TOKEN

    def test_rejected_save_changes_nothing_and_never_localizes_the_icon(self, update_flow):
        stored = update_flow["stored"]
        request = _update_request([_masked_server("mcp", url=OTHER_URL)], icon_url="https://icons.example.com/a.png")

        with pytest.raises(ExtendedHTTPException) as raised:
            _run_update(request)

        assert raised.value.code == 400
        assert "mcp" in raised.value.message
        update_flow["icon"].assert_not_called()
        update_flow["save"].assert_not_called()
        update_flow["new_version"].assert_not_called()
        update_flow["re_review"].assert_not_called()
        assert stored.mcp_servers[0].config.auth_token == PARENT_TOKEN
        assert stored.mcp_servers[0].config.url == STORED_URL

    def test_persisted_payload_and_new_version_never_contain_the_mask(self, update_flow):
        stored = update_flow["stored"]

        _run_update(_update_request([_masked_server("mcp")], system_prompt="Changed Prompt"))

        update_flow["new_version"].assert_called_once()
        versioned_request = update_flow["new_version"].call_args.kwargs["request"]
        assert MASK not in json.dumps(jsonable_encoder(stored.mcp_servers))
        assert MASK not in json.dumps(jsonable_encoder(versioned_request.mcp_servers))


def _create_user() -> MagicMock:
    user = MagicMock(spec=User)
    user.id = "creator-1"
    user.username = "creator"
    user.name = "Creator"
    return user


@pytest.fixture
def create_flow():
    with ExitStack() as stack:
        mocks = {
            "save": stack.enter_context(patch.object(Assistant, "save")),
            "repository": stack.enter_context(patch(f"{MANAGEMENT}.AssistantRepository")),
            "clone_events": stack.enter_context(patch(f"{MANAGEMENT}.AssistantCloneEventRepository")),
            "initial_version": stack.enter_context(
                patch(
                    "codemie.service.assistant.assistant_version_service.AssistantVersionService.create_initial_version"
                )
            ),
        }
        for collaborator in (
            patch(f"{MANAGEMENT}.project_access_check"),
            patch(f"{MANAGEMENT}.ensure_application_exists"),
            patch(f"{MANAGEMENT}.GuardrailService.sync_guardrail_assignments_for_entity"),
            patch(f"{MANAGEMENT}._track_assistant_management_metric"),
            patch(f"{MANAGEMENT}.AssistantIconService.localize_icon", return_value=None),
            patch(f"{MANAGEMENT}.Assistant.find_by_id", return_value=None),
            patch(
                "codemie.service.llm.model_availability_service.ModelAvailabilityService.validate_model_for_asset_creation"
            ),
        ):
            stack.enter_context(collaborator)
        yield mocks


def _id_referenced_masked_server(name: str) -> MCPServerDetails:
    return MCPServerDetails.model_validate(
        {
            "name": name,
            "config": {"url": STORED_URL},
            "settings": {
                "id": "integration-1",
                "credential_type": "MCP",
                "project_name": "demo",
                "credential_values": [{"key": "TOKEN", "value": MASK}],
            },
            "mcp_connect_auth_token": {
                "id": "integration-2",
                "credential_type": "AuthToken",
                "project_name": "demo",
                "credential_values": [{"key": "AUTH", "value": MASK}],
            },
        }
    )


class TestCreateRouteRejectsMaskedSecrets:
    def test_clone_with_masked_header_is_rejected_and_nothing_is_saved(self, create_flow):
        request = _update_request([_masked_server("mcp")], source_assistant_id="source-1")

        with pytest.raises(ExtendedHTTPException) as raised:
            create_assistant(request, user=_create_user())

        assert raised.value.code == 400
        assert "mcp" in raised.value.message
        assert "headers.Authorization" in raised.value.message
        create_flow["save"].assert_not_called()
        create_flow["initial_version"].assert_not_called()
        create_flow["clone_events"].return_value.log_clone_event.assert_not_called()

    def test_masked_secret_in_any_server_is_rejected(self, create_flow):
        request = _update_request([_server("plain", PARENT_TOKEN), _masked_server("second")])

        with pytest.raises(ExtendedHTTPException) as raised:
            create_assistant(request, user=_create_user())

        assert raised.value.code == 400
        assert "second" in raised.value.message
        create_flow["save"].assert_not_called()

    def test_integration_referenced_servers_pass_through_to_save(self, create_flow):
        request = _update_request([_id_referenced_masked_server("mcp")], source_assistant_id="source-1")

        response = create_assistant(request, user=_create_user())

        assert response.message == "Specified assistant saved"
        create_flow["save"].assert_called_once()


class TestVirtualModelRouteRejectsMaskedSecrets:
    @staticmethod
    def _call(servers: list[MCPServerDetails]):
        import asyncio

        raw = MagicMock()
        raw.state = SimpleNamespace(uuid="req-1", wait_for_disconnect=AsyncMock())
        # A real request: `ask_virtual_assistant` builds an `Assistant` through its constructor, which validates.
        request = VirtualAssistantChatRequest(mcp_servers=servers, llm_model_type="m")
        user = MagicMock(spec=User)
        user.current_project = "demo"
        user.name = "Creator"
        with (
            patch.object(execution, "run_in_assistant_chat_executor", new=AsyncMock(return_value="ok")) as to_thread,
            patch.object(execution.asyncio, "create_task"),
            patch.object(execution.MCPAccessControlService, "sanitize_for_save", side_effect=lambda s: list(s)),
        ):
            asyncio.run(execution.ask_virtual_assistant(raw, MagicMock(), request, user))
        return to_thread

    def test_masked_secret_in_the_body_is_rejected_before_inference(self):
        with pytest.raises(ExtendedHTTPException) as raised:
            self._call([_masked_server("mcp")])

        assert raised.value.code == 400
        assert "mcp" in raised.value.message

    def test_integration_referenced_servers_run_inference(self):
        to_thread = self._call([_id_referenced_masked_server("mcp")])

        to_thread.assert_called_once()


_MASKED_ROUTES = frozenset(
    {
        ("GET", "/v1/assistants"),
        ("GET", "/v1/assistants/id/{assistant_id}"),
        ("GET", "/v1/assistants/slug/{assistant_slug}"),
        ("GET", "/v1/assistants/{assistant_id}/versions"),
        ("GET", "/v1/assistants/{assistant_id}/versions/{version_number}"),
        ("GET", "/v1/assistants/{assistant_id}/versions/{version1}/compare/{version2}"),
        ("GET", "/v1/skills/{skill_id}"),
        ("POST", "/v1/skills"),
        ("PUT", "/v1/skills/{skill_id}"),
        ("POST", "/v1/skills/import"),
    }
)
_STATIC_TEMPLATE_ROUTES = frozenset(
    {
        ("GET", "/v1/assistants/prebuilt"),
        ("GET", "/v1/assistants/prebuilt/{slug}"),
    }
)
_OUT_OF_SCOPE_PREFIXES = ("/v1/workflows",)
_MCP_SERVER_SCHEMAS = ("MCPServerDetails", "MCPServerDetails-Input", "MCPServerDetails-Output")


def _schema_references(node, found: set[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref":
                found.add(value.rsplit("/", 1)[-1])
            else:
                _schema_references(value, found)
    elif isinstance(node, list):
        for item in node:
            _schema_references(item, found)


def _reachable_schemas(roots: set[str], schemas: dict) -> set[str]:
    reached: set[str] = set()
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in reached:
            continue
        reached.add(name)
        children: set[str] = set()
        _schema_references(schemas.get(name, {}), children)
        pending.extend(children - reached)
    return reached


def _routes_reaching_mcp_server_details(openapi: dict) -> set[tuple[str, str]]:
    schemas = openapi["components"]["schemas"]
    reaching = set()
    for path, operations in openapi["paths"].items():
        for method, operation in operations.items():
            roots: set[str] = set()
            for code, response in operation.get("responses", {}).items():
                if code.startswith("2"):
                    _schema_references(response, roots)
            if _reachable_schemas(roots, schemas) & set(_MCP_SERVER_SCHEMAS):
                reaching.add((method.upper(), path))
    return reaching


def _unaccounted_routes(openapi: dict, masked_routes: frozenset[tuple[str, str]]) -> list[str]:
    return sorted(
        f"{method} {path}"
        for method, path in _routes_reaching_mcp_server_details(openapi)
        if (method, path) not in masked_routes
        and (method, path) not in _STATIC_TEMPLATE_ROUTES
        and not path.startswith(_OUT_OF_SCOPE_PREFIXES)
    )


class TestMaskedRouteRegistry:
    @pytest.fixture(scope="class")
    def openapi(self) -> dict:
        return load_guarded_app_dump()["openapi"]

    def test_every_masked_route_exists_in_the_application(self, openapi):
        declared = {(method.upper(), path) for path, operations in openapi["paths"].items() for method in operations}

        assert declared >= _MASKED_ROUTES

    def test_every_route_whose_response_reaches_mcp_server_details_is_accounted_for(self, openapi):
        unaccounted = _unaccounted_routes(openapi, _MASKED_ROUTES)

        assert unaccounted == [], f"Routes returning MCPServerDetails without masking: {unaccounted}"

    def test_a_route_missing_from_the_masked_list_is_flagged_with_its_path(self, openapi):
        without_detail_by_id = _MASKED_ROUTES - {("GET", "/v1/assistants/id/{assistant_id}")}

        unaccounted = _unaccounted_routes(openapi, without_detail_by_id)

        assert unaccounted == ["GET /v1/assistants/id/{assistant_id}"]
