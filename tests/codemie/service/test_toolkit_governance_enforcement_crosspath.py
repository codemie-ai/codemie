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

"""
Cross-path toolkit governance enforcement tests.

EPMCDME-15095 wired `enforce_toolkit_policy` / `enforce_toolkit_policy_for_tools`
(defined in `codemie.service.toolkit_governance_service`) into eleven call sites across
seven production modules, one call site per commit:

 1. `create_assistant`                                  (codemie.rest_api.routers.assistant.management)
 2. `update_assistant`                                  (codemie.rest_api.routers.assistant.management)
 3. `AssistantVersionService.rollback_to_version`        (codemie.service.assistant.assistant_version_service)
 4. `SkillService.create_skill`                          (codemie.service.skill_service)
 5. `SkillService.update_skill`                          (codemie.service.skill_service)
 6. `SkillService.attach_skill_to_assistant`              (codemie.service.skill_service)
 7. `SkillService.bulk_attach_skill_to_assistants`        (codemie.service.skill_service)
 8. `WorkflowService.create_workflow`                     (codemie.service.workflow_service)
 9. `WorkflowService.update_workflow`                     (codemie.service.workflow_service)
10. `_validate_sub_assistant`                             (codemie.rest_api.routers.assistant._sub_assistants)
11. `WorkflowVersionService.rollback_to_version`          (codemie.service.workflow.workflow_version_service,
                                                          via `save_validation.validate`)

Each call site already has its own dedicated tests (committed alongside the commit that
wired it) proving *that specific site's* mock rig works end to end, and the governance
service itself (`enforce_toolkit_policy` / `enforce_toolkit_policy_for_tools` /
`_check_entry`) has its own exhaustive unit tests. Neither of those catches a regression
where a later refactor accidentally deletes or reorders one guard call while leaving the
surrounding code, and that site's own older tests, untouched (e.g. an older test that
mocks a broader chunk of the function and never exercises the real guard line at all).

This module is the single place that submits the *same* unapproved toolkit/tool
selection (toolkit "Git", tool "git_clone" — an approved toolkit but a not-approved tool,
exercising `_check_entry`'s stricter tool-subset branch) through all eleven call sites, one
independent test per site. Every sub-test patches only the specific `enforce_toolkit_policy`
/ `enforce_toolkit_policy_for_tools` name imported into *that* production module and
asserts both `pytest.raises(ValidationException)` and that persistence never happened.
If any one site's guard call were removed, only that site's own test here would fail —
nothing else in this module masks it.
"""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
import yaml as _yaml
from fastapi import BackgroundTasks

from codemie.core.exceptions import ValidationException
from codemie.core.models import CreatedByUser
from codemie.core.workflow_models import (
    WorkflowConfig,
    WorkflowMode,
    WorkflowNextState,
    WorkflowState,
    WorkflowTool,
)
from codemie.rest_api.models.assistant import (
    Assistant,
    AssistantConfiguration,
    AssistantRequest,
    SubAssistantPublishSettings,
    ToolDetails,
    ToolKitDetails,
)
from codemie.rest_api.models.skill import (
    Skill,
    SkillCreateRequest,
    SkillUpdateRequest,
    SkillVisibility,
)
from codemie.rest_api.security.user import User
from codemie.rest_api.routers.assistant._sub_assistants import _validate_sub_assistant
from codemie.rest_api.routers.assistant.management import create_assistant, update_assistant
from codemie.service.assistant.assistant_repository import AssistantRepository
from codemie.service.assistant.assistant_version_service import AssistantVersionService
from codemie.service.skill_service import SkillService
from codemie.service.toolkit_governance_service import (
    _check_entry,
    enforce_toolkit_policy,
    enforce_toolkit_policy_for_tools,
)
from codemie.service.workflow_service import WorkflowService
from tests.codemie.service.test_skill_service import create_assistant_mock

# The shared unapproved payload every sub-test below submits: "Git" IS an approved
# toolkit under the fixture policy used in the bonus sanity test at the bottom of this
# module, but "git_clone" is NOT in its approved tool list. This exercises the stricter
# of the two rejection branches in `_check_entry` (tool-not-in-allowed-list), not merely
# "toolkit unknown".
UNAPPROVED_TOOLKIT = ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_clone")])
UNAPPROVED_TOOL_NAME = "git_clone"
REJECTION_MESSAGE = "Tool 'git_clone' in toolkit 'Git' is not approved by platform policy."


def _build_user() -> User:
    user = MagicMock(spec=User)
    user.id = "user-123"
    user.username = "testuser"
    user.name = "Test User"
    user.is_admin = False
    return user


# =============================================================================
# 1. Assistant create
# =============================================================================


class TestSite1AssistantCreate:
    def _build_request(self) -> AssistantRequest:
        return AssistantRequest(
            name="Governed Assistant",
            description="Test Description",
            system_prompt="Test Prompt",
            project="demo",
            slug="governed-assistant-slug",
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
            toolkits=[UNAPPROVED_TOOLKIT],
        )

    def _patches(self):
        return [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch("codemie.rest_api.routers.assistant.management.ensure_application_exists"),
            patch("codemie.service.assistant.assistant_version_service.AssistantVersionService.create_initial_version"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
        ]

    def test_create_assistant_rejects_unapproved_toolkit_before_save(self):
        request = self._build_request()
        user = _build_user()

        ctx_managers = self._patches()
        for cm in ctx_managers:
            cm.start()
        try:
            with patch(
                "codemie.rest_api.routers.assistant.management.enforce_toolkit_policy",
                side_effect=ValidationException(REJECTION_MESSAGE),
            ) as mock_enforce:
                with patch.object(Assistant, "save") as mock_save:
                    with pytest.raises(ValidationException):
                        create_assistant(request, user=user)

                    mock_enforce.assert_called_once_with(request.toolkits, user)
                    mock_save.assert_not_called()
        finally:
            for cm in ctx_managers:
                cm.stop()


# =============================================================================
# 2. Assistant update
# =============================================================================


class TestSite2AssistantUpdate:
    def _build_request(self) -> AssistantRequest:
        return AssistantRequest(
            name="Governed Assistant",
            description="Test Description",
            system_prompt="Test Prompt",
            project="demo",
            slug="governed-assistant-slug",
            llm_model_type="gpt-4o",
            skip_integration_validation=True,
            toolkits=[UNAPPROVED_TOOLKIT],
        )

    def _build_mock_assistant(self):
        assistant = MagicMock(spec=Assistant)
        assistant.id = "assistant-123"
        assistant.project = "demo"
        assistant.is_global = False
        assistant.context = None
        assistant.mcp_servers = []
        return assistant

    def _patches(self, mock_assistant):
        return [
            patch("codemie.rest_api.routers.assistant.management.project_access_check"),
            patch(
                "codemie.rest_api.routers.assistant.management.get_assistant_by_id_or_raise",
                return_value=mock_assistant,
            ),
            patch("codemie.rest_api.routers.assistant.management.check_user_can_access_assistant"),
            patch("codemie.rest_api.routers.assistant.management._validate_remote_entities_and_raise"),
            patch(
                "codemie.rest_api.routers.assistant.management.GuardrailService.sync_guardrail_assignments_for_entity"
            ),
            patch("codemie.rest_api.routers.assistant.management._track_assistant_management_metric"),
        ]

    def test_update_assistant_rejects_unapproved_toolkit_before_persistence(self):
        request = self._build_request()
        mock_assistant = self._build_mock_assistant()
        user = _build_user()

        ctx_managers = self._patches(mock_assistant)
        for cm in ctx_managers:
            cm.start()
        try:
            with patch(
                "codemie.rest_api.routers.assistant.management.enforce_toolkit_policy",
                side_effect=ValidationException(REJECTION_MESSAGE),
            ) as mock_enforce:
                with patch.object(AssistantRepository, "update") as mock_update:
                    with pytest.raises(ValidationException):
                        update_assistant("assistant-123", request, BackgroundTasks(), user=user)

                    mock_enforce.assert_called_once_with(request.toolkits, user)
                    mock_update.assert_not_called()
        finally:
            for cm in ctx_managers:
                cm.stop()


# =============================================================================
# 3. Assistant rollback
# =============================================================================


class TestSite3AssistantRollback:
    def test_rollback_rejects_unapproved_toolkit_before_save(self):
        mock_assistant = MagicMock()
        mock_assistant.id = "assistant-456"
        mock_assistant.version_count = 3
        user = _build_user()

        with patch(
            "codemie.service.assistant.assistant_version_service.enforce_toolkit_policy",
            side_effect=ValidationException(REJECTION_MESSAGE),
        ) as mock_enforce:
            with patch(
                "codemie.service.assistant.assistant_version_service.AssistantConfiguration"
            ) as mock_config_class:
                with patch.object(AssistantVersionService, "get_version") as mock_get_version:
                    target_config = MagicMock(spec=AssistantConfiguration)
                    target_config.toolkits = [UNAPPROVED_TOOLKIT]
                    mock_get_version.return_value = target_config

                    mock_new_config = MagicMock()
                    mock_config_class.return_value = mock_new_config

                    with pytest.raises(ValidationException):
                        AssistantVersionService.rollback_to_version(
                            assistant=mock_assistant, target_version_number=1, user=user
                        )

                    mock_enforce.assert_called_once_with(target_config.toolkits, user)
                    mock_new_config.save.assert_not_called()


# =============================================================================
# 4. Skill create
# =============================================================================


class TestSite4SkillCreate:
    def _build_request(self) -> SkillCreateRequest:
        return SkillCreateRequest(
            name="new-skill",
            description="New skill description",
            content="New skill content " * 20,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=[],
            toolkits=[UNAPPROVED_TOOLKIT],
        )

    def test_create_skill_rejects_unapproved_toolkit_before_persistence(self):
        from codemie.repository.skill_repository import SkillRepository

        request = self._build_request()
        user = _build_user()

        with patch.object(SkillRepository, "get_by_name_author_project", return_value=None):
            with patch.object(SkillRepository, "create") as mock_create:
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException(REJECTION_MESSAGE),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.create_skill(request, user)

                    mock_enforce.assert_called_once_with(request.toolkits, user)
                    mock_create.assert_not_called()


# =============================================================================
# 5. Skill update
# =============================================================================


class TestSite5SkillUpdate:
    def _owner_user(self) -> User:
        return User(
            id="owner-123",
            username="owner",
            name="Owner User",
            project_names=["project-a", "project-b"],
            admin_project_names=[],
        )

    def _sample_skill(self, owner: User) -> Skill:
        return Skill(
            id=str(uuid4()),
            name="existing-skill",
            description="Existing skill description",
            content="# Existing Skill\n\nExisting content with sufficient length." * 10,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=["development"],
            created_by=CreatedByUser(id=owner.id, name=owner.name, username=owner.username),
            created_date=datetime.now(UTC),
        )

    def test_update_skill_rejects_unapproved_toolkit_before_persistence(self):
        from codemie.repository.skill_repository import SkillRepository

        owner = self._owner_user()
        sample_skill = self._sample_skill(owner)
        request = SkillUpdateRequest(toolkits=[UNAPPROVED_TOOLKIT])

        with patch.object(SkillRepository, "get_by_id", return_value=sample_skill):
            with patch.object(SkillRepository, "update") as mock_update:
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException(REJECTION_MESSAGE),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.update_skill(sample_skill.id, request, owner)

                    mock_enforce.assert_called_once_with(request.toolkits, owner)
                    mock_update.assert_not_called()


# =============================================================================
# 6. Skill attach (single)
# =============================================================================


class TestSite6SkillAttachSingle:
    def _owner_user(self) -> User:
        return User(
            id="owner-123",
            username="owner",
            name="Owner User",
            project_names=["project-a", "project-b"],
            admin_project_names=[],
        )

    def _sample_skill(self, owner: User) -> Skill:
        return Skill(
            id=str(uuid4()),
            name="existing-skill",
            description="Existing skill description",
            content="# Existing Skill\n\nExisting content with sufficient length." * 10,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=["development"],
            created_by=CreatedByUser(id=owner.id, name=owner.name, username=owner.username),
            created_date=datetime.now(UTC),
            toolkits=[UNAPPROVED_TOOLKIT],
        )

    def test_attach_skill_rejects_unapproved_toolkit_before_mutation(self):
        from codemie.repository.skill_repository import SkillRepository

        owner = self._owner_user()
        sample_skill = self._sample_skill(owner)
        mock_assistant = create_assistant_mock(
            created_by=CreatedByUser(id=owner.id, name=owner.name, username=owner.username), skill_ids=[]
        )

        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.return_value = mock_assistant
            with patch.object(SkillRepository, "get_by_id", return_value=sample_skill):
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException(REJECTION_MESSAGE),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.attach_skill_to_assistant("asst-123", sample_skill.id, owner)

                    mock_enforce.assert_called_once_with(sample_skill.toolkits or [], owner)

        assert sample_skill.id not in mock_assistant.skill_ids
        assert not mock_assistant._update_called


# =============================================================================
# 7. Skill attach (bulk)
# =============================================================================


class TestSite7SkillAttachBulk:
    def _owner_user(self) -> User:
        return User(
            id="owner-123",
            username="owner",
            name="Owner User",
            project_names=["project-a", "project-b"],
            admin_project_names=[],
        )

    def _sample_skill(self, owner: User) -> Skill:
        return Skill(
            id=str(uuid4()),
            name="existing-skill",
            description="Existing skill description",
            content="# Existing Skill\n\nExisting content with sufficient length." * 10,
            project="project-a",
            visibility=SkillVisibility.PRIVATE,
            categories=["development"],
            created_by=CreatedByUser(id=owner.id, name=owner.name, username=owner.username),
            created_date=datetime.now(UTC),
            toolkits=[UNAPPROVED_TOOLKIT],
        )

    def test_bulk_attach_skill_rejects_unapproved_toolkit_before_any_assistant_processed(self):
        from codemie.repository.skill_repository import SkillRepository

        owner = self._owner_user()
        sample_skill = self._sample_skill(owner)
        mock_assistant_a = create_assistant_mock(
            created_by=CreatedByUser(id=owner.id, name=owner.name, username=owner.username), skill_ids=[]
        )
        mock_assistant_b = create_assistant_mock(
            created_by=CreatedByUser(id=owner.id, name=owner.name, username=owner.username), skill_ids=[]
        )

        with patch("codemie.rest_api.models.assistant.Assistant") as mock_assistant_class:
            mock_assistant_class.find_by_id.side_effect = [mock_assistant_a, mock_assistant_b]
            with patch.object(SkillRepository, "get_by_id", return_value=sample_skill):
                with patch(
                    "codemie.service.skill_service.enforce_toolkit_policy",
                    side_effect=ValidationException(REJECTION_MESSAGE),
                ) as mock_enforce:
                    with pytest.raises(ValidationException):
                        SkillService.bulk_attach_skill_to_assistants(sample_skill.id, ["asst-a", "asst-b"], owner)

                    # Checked once for the skill, before the per-assistant loop even starts.
                    mock_enforce.assert_called_once_with(sample_skill.toolkits or [], owner)
                    mock_assistant_class.find_by_id.assert_not_called()

        assert sample_skill.id not in mock_assistant_a.skill_ids
        assert sample_skill.id not in mock_assistant_b.skill_ids
        assert not mock_assistant_a._update_called
        assert not mock_assistant_b._update_called


# =============================================================================
# 8. Workflow create
# =============================================================================


class TestSite8WorkflowCreate:
    def test_create_workflow_rejects_unapproved_tool_before_save(self):
        ws = WorkflowService()
        user = User(id="123", username="testuser", name="Test User", project_names=["demo"])
        new_workflow_config = WorkflowConfig(
            id="wf_new",
            name="New Workflow",
            description="d",
            project="demo",
            tools=[WorkflowTool(id="t1", tool=UNAPPROVED_TOOL_NAME)],
        )
        mock_save = MagicMock()
        object.__setattr__(new_workflow_config, "save", mock_save)

        with patch(
            "codemie.service.workflow_service.enforce_toolkit_policy_for_tools",
            side_effect=ValidationException(REJECTION_MESSAGE),
        ) as mock_enforce:
            with pytest.raises(ValidationException):
                ws.create_workflow(new_workflow_config, user)

            mock_enforce.assert_called_once_with([UNAPPROVED_TOOL_NAME], user)
            mock_save.assert_not_called()


# =============================================================================
# 9. Workflow update
# =============================================================================


class TestSite9WorkflowUpdate:
    def test_update_workflow_rejects_unapproved_tool_before_persistence(self):
        ws = WorkflowService()
        user = User(id="123", username="testuser", name="Test User", project_names=["demo"])
        stored_config = WorkflowConfig(
            id="workflow_123",
            name="Test Workflow",
            description="A test workflow",
            yaml_config="",
            states=[
                WorkflowState(
                    id="state1", assistant_id="assistant1", task="task1", next=WorkflowNextState(state_id="end")
                )
            ],
        )
        mock_update = MagicMock()
        object.__setattr__(stored_config, "update", mock_update)

        new_yaml = _yaml.dump({"tools": [{"id": "t1", "tool": UNAPPROVED_TOOL_NAME}], "assistants": []})
        updated_workflow_config = WorkflowConfig(
            name=stored_config.name,
            description=stored_config.description,
            project="demo",
            mode=WorkflowMode.SEQUENTIAL,
            yaml_config=new_yaml,
        )

        with patch(
            "codemie.service.workflow_service.enforce_toolkit_policy_for_tools",
            side_effect=ValidationException(REJECTION_MESSAGE),
        ) as mock_enforce:
            with pytest.raises(ValidationException):
                ws.update_workflow(stored_config, updated_workflow_config, user)

            mock_enforce.assert_called_once_with([UNAPPROVED_TOOL_NAME], user)
            mock_update.assert_not_called()


# =============================================================================
# 10. Marketplace sub-assistant publish
# =============================================================================


class TestSite10MarketplaceSubAssistantPublish:
    def test_validate_sub_assistant_rejects_unapproved_toolkit_before_mutation(self):
        """CR-002: governance moved from `_apply_sub_assistant_settings` (Phase 2, the
        per-item publish loop) to `_validate_sub_assistant` (Phase 1, pre-validation), so
        every sub-assistant in a publish batch is checked before any is published."""
        user = User(id="123", username="testuser", name="Test User", project_names=["demo"])
        parent_assistant = MagicMock(id="456")
        sub_assistant = Assistant(
            id="789",
            name="Sub Assistant",
            description="Sub Description",
            system_prompt="Sub Prompt",
            toolkits=[],
            is_global=False,
        )
        original_toolkits = sub_assistant.toolkits
        settings = SubAssistantPublishSettings(assistant_id="789", toolkits=[UNAPPROVED_TOOLKIT])

        with (
            patch(
                "codemie.rest_api.routers.assistant._sub_assistants.get_assistant_by_id_or_raise",
                return_value=sub_assistant,
            ),
            patch("codemie.rest_api.routers.assistant._sub_assistants.check_user_can_access_assistant"),
            patch(
                "codemie.rest_api.routers.assistant._sub_assistants.enforce_toolkit_policy",
                side_effect=ValidationException(REJECTION_MESSAGE),
            ) as mock_enforce,
        ):
            with pytest.raises(ValidationException):
                _validate_sub_assistant("789", parent_assistant, user, {"789": settings})

            mock_enforce.assert_called_once_with(settings.toolkits, user)

        assert sub_assistant.toolkits is original_toolkits


# =============================================================================
# 11. Workflow revision rollback
# =============================================================================


class TestSite11WorkflowRollback:
    def test_rollback_rejects_unapproved_tool_before_save(self):
        from codemie.core.workflow_models.workflow_config import YamlConfigHistory
        from codemie.service.workflow.workflow_version_service import WorkflowVersionService

        user = User(id="123", username="testuser", name="Test User", project_names=["demo"])
        old_yaml = _yaml.dump({"tools": [{"id": "t1", "tool": UNAPPROVED_TOOL_NAME}], "assistants": []})
        workflow = WorkflowConfig(
            id="workflow_123",
            name="Test Workflow",
            description="d",
            project="demo",
            mode=WorkflowMode.SEQUENTIAL,
            yaml_config="tools: []\nassistants: []\n",
            yaml_config_history=[YamlConfigHistory(yaml_config=old_yaml, date=datetime.now(UTC))],
        )
        mock_update = MagicMock()
        object.__setattr__(workflow, "update", mock_update)

        with (
            patch(
                "codemie.workflows.workflow.WorkflowExecutor.validate_workflow_with_report", return_value=(None, None)
            ),
            patch(
                "codemie.service.workflow.save_validation.enforce_toolkit_policy_for_tools",
                side_effect=ValidationException(REJECTION_MESSAGE),
            ) as mock_enforce,
        ):
            with pytest.raises(ValidationException):
                WorkflowVersionService.rollback_to_version(workflow, revision_index=0, user=user)

            mock_enforce.assert_called_once_with([UNAPPROVED_TOOL_NAME], user)
            mock_update.assert_not_called()

        assert workflow.yaml_config == "tools: []\nassistants: []\n"


# =============================================================================
# Bonus: real (unmocked) policy sanity check
# =============================================================================


class TestRealPolicySanityCheck:
    """Not one of the ten required sub-tests. Confirms that the shared UNAPPROVED_TOOLKIT
    payload actually IS rejected by the real, unmocked `enforce_toolkit_policy` under a
    policy that approves toolkit "Git" with only tool "git_read_file" - i.e. that the
    ValidationException every site-specific test above simulates via mocking is backed by
    real governance-service behavior, not just a plausible-looking side_effect string."""

    def _policy_approving_git_read_file_only(self):
        from codemie.rest_api.models.toolkit_governance_policy import (
            ToolkitGovernancePolicy,
            ToolkitPolicyEntry,
        )

        return ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Git", tools=["git_read_file"])])

    def test_real_enforce_toolkit_policy_rejects_unapproved_tool_in_approved_toolkit(self):
        user = _build_user()
        with patch(
            "codemie.service.toolkit_governance_service.resolve_toolkit_policy",
            return_value=self._policy_approving_git_read_file_only(),
        ):
            with pytest.raises(ValidationException, match="Tool 'git_clone'"):
                enforce_toolkit_policy([UNAPPROVED_TOOLKIT], user)

    def test_real_enforce_toolkit_policy_allows_the_one_approved_tool(self):
        user = _build_user()
        approved_entry = ToolKitDetails(toolkit="Git", tools=[ToolDetails(name="git_read_file")])
        with patch(
            "codemie.service.toolkit_governance_service.resolve_toolkit_policy",
            return_value=self._policy_approving_git_read_file_only(),
        ):
            # Must not raise.
            enforce_toolkit_policy([approved_entry], user)

    def test_check_entry_rejects_unlisted_toolkit_entirely(self):
        approved = {"Git": ["git_read_file"]}
        with pytest.raises(ValidationException, match="Toolkit 'OtherToolkit'"):
            _check_entry("OtherToolkit", "any_tool", approved)

    def test_real_enforce_toolkit_policy_for_tools_names_tool_and_formats_toolkit(self):
        """EPMCDME-15101 regression: `gitlab` is filed under the real, autodiscovered
        `VcsToolkit`, whose `toolkit` field is declared `ToolSet` (not `str`), so pydantic
        keeps the `ToolSet.VCS` member as-is through `.model_dump()`. Before the fix, the
        f-string in `_check_entry` rendered that as the literal `ToolSet.VCS` on Python
        3.12 (str+Enum `__format__` regression), and the tool-name-only enforcement path
        (what a workflow's stored tool list goes through) never named the tool at all
        because the toolkit-not-approved branch raised before looking at it."""
        from codemie.rest_api.models.toolkit_governance_policy import (
            ToolkitGovernancePolicy,
            ToolkitPolicyEntry,
        )

        user = _build_user()
        policy = ToolkitGovernancePolicy(approved_toolkits=[ToolkitPolicyEntry(toolkit="Research", tools=None)])
        with patch(
            "codemie.service.toolkit_governance_service.resolve_toolkit_policy",
            return_value=policy,
        ):
            with pytest.raises(
                ValidationException,
                match=r"Tool 'gitlab' in toolkit 'VCS' is not approved by platform policy\.",
            ):
                enforce_toolkit_policy_for_tools(["gitlab"], user)
