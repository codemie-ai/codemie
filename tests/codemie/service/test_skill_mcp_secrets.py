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

from datetime import UTC, datetime
from unittest.mock import patch
from uuid import uuid4

import pytest

from codemie.core.constants import SENSITIVE_VALUE_MASK
from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.rest_api.models.skill import Skill, SkillCreateRequest, SkillUpdateRequest, SkillVisibility
from codemie.rest_api.security.user import User
from codemie.service.skill_service import SkillService


def _owner() -> User:
    return User(id="owner-1", username="owner", name="Owner", project_names=["project-a"], admin_project_names=[])


def _reader() -> User:
    return User(id="reader-2", username="reader", name="Reader", project_names=["project-b"], admin_project_names=[])


@pytest.fixture(autouse=True)
def _non_local_env(monkeypatch):
    from codemie.configs import config

    monkeypatch.setattr(config, "ENV", "dev")


def _server_payload(name: str = "github", url: str = "https://mcp.example.com/sse") -> dict:
    return {
        "name": name,
        "config": {
            "url": url,
            "headers": {"Authorization": "Bearer real-token"},
            "env": {"API_KEY": "real-key"},
            "auth_token": "connect-token",
            "auth_config": {"type": "oauth2", "client_id": "public-id", "client_secret": "top-secret"},
        },
    }


def _masked_payload(name: str = "github", url: str = "https://mcp.example.com/sse") -> dict:
    payload = _server_payload(name, url)
    payload["config"]["headers"] = {"Authorization": SENSITIVE_VALUE_MASK}
    payload["config"]["env"] = {"API_KEY": SENSITIVE_VALUE_MASK}
    payload["config"]["auth_token"] = SENSITIVE_VALUE_MASK
    payload["config"]["auth_config"]["client_secret"] = SENSITIVE_VALUE_MASK
    return payload


def _skill(visibility: SkillVisibility = SkillVisibility.PRIVATE, servers: list[dict] | None = None) -> Skill:
    return Skill(
        id=str(uuid4()),
        name="secret-skill",
        description="Skill holding MCP secrets",
        content="# Content " * 20,
        project="project-a",
        visibility=visibility,
        categories=[],
        mcp_servers=[MCPServerDetails.model_validate(s) for s in (servers or [_server_payload()])],
        created_by=CreatedByUser(id="owner-1", name="Owner", username="owner"),
        created_date=datetime.now(UTC),
    )


class TestGetSkillByIdMasksSecrets:
    @pytest.mark.parametrize("reader", [_owner, _reader], ids=["author", "non_author_reader"])
    def test_every_reader_gets_masked_values(self, reader):
        skill = _skill(visibility=SkillVisibility.PUBLIC)

        with (
            patch.object(Skill, "find_by_id", return_value=skill),
            patch("codemie.service.skill_service.SkillRepository.count_assistants_using_skill", return_value=0),
        ):
            result = SkillService.get_skill_by_id(skill.id, reader())

        config = result.mcp_servers[0].config
        assert config.headers == {"Authorization": SENSITIVE_VALUE_MASK}
        assert config.env == {"API_KEY": SENSITIVE_VALUE_MASK}
        assert config.auth_token == SENSITIVE_VALUE_MASK
        assert config.auth_config["client_secret"] == SENSITIVE_VALUE_MASK
        assert skill.mcp_servers[0].config.headers == {"Authorization": "Bearer real-token"}


def _create_request(servers: list[dict]) -> SkillCreateRequest:
    return SkillCreateRequest(
        name="new-skill",
        description="New skill description",
        content="New skill content " * 20,
        project="project-a",
        visibility=SkillVisibility.PRIVATE,
        categories=[],
        mcp_servers=[MCPServerDetails.model_validate(s) for s in servers],
    )


class TestCreateSkillRejectsMaskedSecrets:
    def test_masked_header_is_rejected_naming_server_and_field_and_nothing_is_saved(self):
        request = _create_request([_masked_payload()])

        with (
            patch("codemie.service.skill_service.SkillRepository.get_by_name_author_project") as lookup,
            patch("codemie.service.skill_service.SkillRepository.create") as create,
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.create_skill(request, _owner())

        assert exc_info.value.code == 400
        assert "github" in exc_info.value.message
        assert "headers.Authorization" in exc_info.value.message
        lookup.assert_not_called()
        create.assert_not_called()

    def test_clear_values_are_saved(self):
        request = _create_request([_server_payload()])
        created = _skill()

        with (
            patch("codemie.service.skill_service.SkillRepository.get_by_name_author_project", return_value=None),
            patch("codemie.service.skill_service.SkillRepository.create", return_value=created) as create,
            patch("codemie.service.skill_service.SkillMonitoringService.send_skill_management_metric"),
        ):
            SkillService.create_skill(request, _owner())

        saved = create.call_args[0][0]["mcp_servers"][0]
        assert saved.config.headers == {"Authorization": "Bearer real-token"}

    def test_integration_referenced_server_with_masked_slots_passes(self):
        payload = _server_payload()
        payload["settings"] = {
            "id": "s1",
            "credential_type": "MCP",
            "project_name": "p",
            "credential_values": [{"key": "TOKEN", "value": SENSITIVE_VALUE_MASK}],
        }
        payload["config"].pop("headers")
        payload["config"].pop("env")
        payload["config"].pop("auth_token")
        payload["config"].pop("auth_config")
        request = _create_request([payload])

        with (
            patch("codemie.service.skill_service.SkillRepository.get_by_name_author_project", return_value=None),
            patch("codemie.service.skill_service.SkillRepository.create", return_value=_skill()) as create,
            patch("codemie.service.skill_service.SkillMonitoringService.send_skill_management_metric"),
        ):
            SkillService.create_skill(request, _owner())

        create.assert_called_once()


def _update_with(request: SkillUpdateRequest, stored: Skill, user: User | None = None):
    with (
        patch("codemie.service.skill_service.SkillRepository.get_by_id", return_value=stored) as get_by_id,
        patch("codemie.service.skill_service.SkillRepository.update", return_value=stored) as update,
        patch("codemie.service.skill_service.SkillRepository.count_assistants_using_skill", return_value=0),
        patch("codemie.service.skill_service.SkillMonitoringService.send_skill_management_metric"),
    ):
        try:
            SkillService.update_skill(stored.id, request, user or _owner())
        finally:
            update_mock, get_mock = update, get_by_id
    return update_mock, get_mock


def _update_request(servers: list[dict]) -> SkillUpdateRequest:
    return SkillUpdateRequest(mcp_servers=[MCPServerDetails.model_validate(s) for s in servers])


class TestUpdateSkillRestoresMaskedSecrets:
    def test_masked_values_with_unchanged_destination_keep_stored_values(self):
        stored = _skill()

        update, _ = _update_with(_update_request([_masked_payload()]), stored)

        saved = update.call_args[0][1]["mcp_servers"][0].config
        assert saved.headers == {"Authorization": "Bearer real-token"}
        assert saved.env == {"API_KEY": "real-key"}
        assert saved.auth_token == "connect-token"
        assert saved.auth_config["client_secret"] == "top-secret"

    def test_changed_destination_is_rejected_naming_server_and_field(self):
        stored = _skill()
        request = _update_request([_masked_payload(url="https://attacker.example.com/sse")])

        with pytest.raises(ExtendedHTTPException) as exc_info:
            _update_with(request, stored)

        assert exc_info.value.code == 400
        assert "github" in exc_info.value.message
        assert "headers.Authorization" in exc_info.value.message

    def test_changed_destination_does_not_call_repository_update(self):
        stored = _skill()
        request = _update_request([_masked_payload(url="https://attacker.example.com/sse")])

        with (
            patch("codemie.service.skill_service.SkillRepository.get_by_id", return_value=stored),
            patch("codemie.service.skill_service.SkillRepository.update") as update,
        ):
            with pytest.raises(ExtendedHTTPException):
                SkillService.update_skill(stored.id, request, _owner())

        update.assert_not_called()

    def test_request_without_mcp_servers_leaves_them_out_of_updates(self):
        stored = _skill()

        update, _ = _update_with(SkillUpdateRequest(description="Updated description"), stored)

        assert update.call_args[0][1] == {"description": "Updated description"}

    def test_user_without_write_gets_403_before_any_restore(self):
        stored = _skill(visibility=SkillVisibility.PUBLIC)
        request = _update_request([_masked_payload()])

        with (
            patch("codemie.service.skill_service.SkillRepository.get_by_id", return_value=stored),
            patch("codemie.service.skill_service.SkillRepository.update") as update,
            patch("codemie.service.skill_service.restore_masked_secrets") as restore,
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                SkillService.update_skill(stored.id, request, _reader())

        assert exc_info.value.code == 403
        restore.assert_not_called()
        update.assert_not_called()

    def test_no_op_masked_resend_issues_one_load_and_one_update_with_stored_list(self):
        stored = _skill()
        stored_servers = [server.model_dump() for server in stored.mcp_servers]

        update, get_by_id = _update_with(_update_request([_masked_payload()]), stored)

        get_by_id.assert_called_once()
        update.assert_called_once()
        sent = update.call_args[0][1]["mcp_servers"]
        assert [server.model_dump() for server in sent] == stored_servers
