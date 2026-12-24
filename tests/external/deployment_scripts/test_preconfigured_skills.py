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

"""Tests for preconfigured skills loader."""

import pytest
import yaml
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from codemie.core.models import SYSTEM_USER
from codemie.rest_api.models.assistant import ToolKitDetails
from codemie.rest_api.models.skill import Skill, SkillVisibility
from codemie_tools.azure_devops.work_item.toolkit import AzureDevOpsWorkItemToolkitUI
from codemie_tools.base.models import ToolSet
from external.deployment_scripts import preconfigured_skills
from external.deployment_scripts.preconfigured_skills import (
    create_or_update_skill,
    get_preconfigured_skill_id_by_name,
    load_skill_templates,
    manage_preconfigured_skills,
)


SKILL_TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "config" / "templates" / "skill"
SEED_CATEGORIES_FILE = Path(__file__).resolve().parents[3] / "config" / "categories" / "assistant-categories.yaml"


@pytest.fixture(autouse=True)
def resolved_categories():
    """The platform category table is resolved elsewhere (PostgreSQL tests); here the ids pass straight through."""
    with patch.object(
        preconfigured_skills, "_resolve_template_categories", side_effect=lambda ids: list(ids)
    ) as resolver:
        yield resolver


@pytest.fixture
def mock_skill():
    """Create a mock skill."""
    skill = MagicMock(spec=Skill)
    skill.id = "test-skill-id"
    skill.name = "meeting-summary-assistant"
    skill.description = "Generate comprehensive meeting summaries"
    skill.content = "# Meeting Summary Assistant\n\nGenerate summaries..."
    skill.visibility = SkillVisibility.PUBLIC
    skill.categories = ["project-management", "business-analysis"]
    skill.project = "codemie"
    skill.created_by = SYSTEM_USER
    skill.created_date = datetime.now(UTC)
    skill.updated_date = None
    return skill


@pytest.fixture
def skill_template():
    """Create a skill template dictionary."""
    return {
        'name': 'meeting-summary-assistant',
        'description': 'Generate comprehensive meeting summaries',
        'content': '# Meeting Summary Assistant\n\nGenerate summaries...',
        'project': 'codemie',
        'visibility': 'public',
        'categories': ['project-management', 'business-analysis', 'knowledge-management'],
    }


class TestGetPreconfiguredSkillIdByName:
    """Tests for get_preconfigured_skill_id_by_name function."""

    def test_get_existing_skill_id(self):
        """Test getting ID of existing skill."""
        from external.deployment_scripts.preconfigured_skills import preconfigured_skill_ids

        preconfigured_skill_ids['test-skill'] = 'test-id-123'

        result = get_preconfigured_skill_id_by_name('test-skill')

        assert result == 'test-id-123'

    def test_get_nonexistent_skill_id(self):
        """Test getting ID of non-existent skill returns None."""
        result = get_preconfigured_skill_id_by_name('nonexistent-skill')

        assert result is None


class TestLoadSkillTemplates:
    """Tests for load_skill_templates function."""

    def test_load_valid_templates(self, tmp_path):
        """Test loading valid skill templates."""
        (tmp_path / 'skill1.yaml').write_text("name: skill1\ndescription: Test skill 1")
        (tmp_path / 'skill2.yaml').write_text("name: skill2\ndescription: Test skill 2")
        (tmp_path / 'not-a-yaml.txt').write_text("not yaml content")

        with patch('external.deployment_scripts.preconfigured_skills.config') as mock_config:
            mock_config.SKILL_TEMPLATES_DIR = str(tmp_path)
            templates = load_skill_templates()

        assert len(templates) == 2
        assert templates[0]['name'] == 'skill1'
        assert templates[1]['name'] == 'skill2'

    @patch('external.deployment_scripts.preconfigured_skills.config.SKILL_TEMPLATES_DIR')
    def test_load_templates_dir_not_exists(self, mock_templates_dir):
        """Test loading when directory doesn't exist."""
        mock_templates_dir.exists.return_value = False

        templates = load_skill_templates()

        assert templates == []


class TestCreateOrUpdateSkill:
    """Tests for create_or_update_skill function."""

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.update')
    def test_update_existing_skill(self, mock_update, mock_get_by_name, mock_skill, skill_template):
        """Test updating an existing skill."""
        mock_get_by_name.return_value = mock_skill
        mock_update.return_value = mock_skill

        skill_id = create_or_update_skill(skill_template)

        assert skill_id == mock_skill.id
        mock_get_by_name.assert_called_once_with(
            name='meeting-summary-assistant',
            author_id=SYSTEM_USER.id,
            project='codemie',
        )
        mock_update.assert_called_once()

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.create')
    def test_create_new_skill(self, mock_create, mock_get_by_name, mock_skill, skill_template):
        """Test creating a new skill."""
        mock_get_by_name.return_value = None
        mock_skill.id = 'new-skill-id'
        mock_create.return_value = mock_skill

        skill_id = create_or_update_skill(skill_template)

        assert skill_id == 'new-skill-id'
        mock_get_by_name.assert_called_once()
        mock_create.assert_called_once()

        # Verify create was called with correct data
        call_args = mock_create.call_args[0][0]
        assert call_args['name'] == 'meeting-summary-assistant'
        assert call_args['created_by'] == SYSTEM_USER
        assert call_args['categories'] == ['project-management', 'business-analysis', 'knowledge-management']

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.create')
    def test_create_skill_stores_the_resolved_platform_ids(
        self, mock_create, mock_get_by_name, mock_skill, resolved_categories
    ):
        """The template's ids are replaced by whatever the platform list resolves them to."""
        mock_get_by_name.return_value = None
        mock_skill.id = 'new-skill-id'
        mock_create.return_value = mock_skill
        resolved_categories.side_effect = None
        resolved_categories.return_value = ['uuid-1', 'other']

        template = {
            'name': 'test-skill',
            'description': 'Test',
            'content': 'Content',
            'categories': ['old_one', 'project-management'],
        }

        create_or_update_skill(template)

        resolved_categories.assert_called_once_with(['old_one', 'project-management'])
        assert mock_create.call_args[0][0]['categories'] == ['uuid-1', 'other']

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.create')
    def test_create_skill_leaves_categories_out_when_the_platform_list_is_unusable(
        self, mock_create, mock_get_by_name, mock_skill, skill_template, resolved_categories
    ):
        mock_get_by_name.return_value = None
        mock_skill.id = 'new-skill-id'
        mock_create.return_value = mock_skill
        resolved_categories.side_effect = None
        resolved_categories.return_value = None

        create_or_update_skill(skill_template)

        assert 'categories' not in mock_create.call_args[0][0]

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.update')
    def test_update_skill_writes_the_resolved_platform_ids(
        self, mock_update, mock_get_by_name, mock_skill, skill_template, resolved_categories
    ):
        mock_get_by_name.return_value = mock_skill
        mock_update.return_value = mock_skill
        resolved_categories.side_effect = None
        resolved_categories.return_value = ['uuid-1']

        create_or_update_skill(skill_template)

        assert mock_update.call_args[0][1]['categories'] == ['uuid-1']

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.update')
    def test_update_skill_never_writes_an_empty_list_when_the_platform_list_is_unusable(
        self, mock_update, mock_get_by_name, mock_skill, skill_template, resolved_categories
    ):
        mock_get_by_name.return_value = mock_skill
        mock_update.return_value = mock_skill
        resolved_categories.side_effect = None
        resolved_categories.return_value = None

        create_or_update_skill(skill_template)

        assert 'categories' not in mock_update.call_args[0][1]


class TestSkillTemplateCategories:
    """The shipped templates name categories the platform list can resolve without falling back."""

    def test_every_shipped_template_category_is_a_seed_id_or_talent_acquisition_or_other(self):
        seed_ids = {row['id'] for row in yaml.safe_load(SEED_CATEGORIES_FILE.read_text(encoding='utf-8'))['categories']}
        allowed = seed_ids | {'talent-acquisition', 'other'}

        templates = sorted(SKILL_TEMPLATES_DIR.glob('*.yaml'))
        assert templates
        for template_file in templates:
            categories = yaml.safe_load(template_file.read_text(encoding='utf-8')).get('categories', [])
            assert len(categories) == len(set(categories)), template_file.name
            assert set(categories) <= allowed, (template_file.name, set(categories) - allowed)

    def test_solution_architect_ends_with_architecture_then_knowledge_management(self):
        template = yaml.safe_load((SKILL_TEMPLATES_DIR / 'solution-architect.yaml').read_text(encoding='utf-8'))

        assert template['categories'] == ['architecture', 'knowledge-management']

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.create')
    def test_create_passes_toolkits_through(self, mock_create, mock_get_by_name, mock_skill, skill_template):
        """Test that a template's toolkits key is parsed and passed through on create."""
        mock_get_by_name.return_value = None
        mock_skill.id = 'new-skill-id'
        mock_create.return_value = mock_skill

        template = {
            **skill_template,
            'toolkits': [{"toolkit": "Azure DevOps Work Item", "tools": [], "label": "Azure DevOps Work Item"}],
        }

        create_or_update_skill(template)

        call_args = mock_create.call_args[0][0]
        assert call_args['toolkits'][0].toolkit == ToolSet.AZURE_DEVOPS_WORK_ITEM

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.update')
    def test_update_passes_toolkits_through(self, mock_update, mock_get_by_name, mock_skill, skill_template):
        """Test that a template's toolkits key is parsed and passed through on update."""
        mock_get_by_name.return_value = mock_skill
        mock_update.return_value = mock_skill

        template = {
            **skill_template,
            'toolkits': [{"toolkit": "Azure DevOps Work Item", "tools": [], "label": "Azure DevOps Work Item"}],
        }

        create_or_update_skill(template)

        call_args = mock_update.call_args[0][1]
        assert call_args['toolkits'][0].toolkit == ToolSet.AZURE_DEVOPS_WORK_ITEM

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.create')
    def test_a_malformed_toolkit_entry_falls_back_to_empty_instead_of_raising(
        self, mock_create, mock_get_by_name, mock_skill, skill_template
    ):
        """A malformed toolkits entry must not raise and abort the whole startup pass."""
        mock_get_by_name.return_value = None
        mock_skill.id = 'new-skill-id'
        mock_create.return_value = mock_skill

        template = {**skill_template, 'toolkits': [{'not_a_valid_field': True}]}

        skill_id = create_or_update_skill(template)

        assert skill_id == mock_skill.id
        assert mock_create.call_args[0][0]['toolkits'] == []

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.create')
    def test_an_unknown_toolkit_name_falls_back_to_empty_instead_of_being_accepted(
        self, mock_create, mock_get_by_name, mock_skill, skill_template
    ):
        """A toolkit name that is not a real ToolSet member must not reach the merged toolkit list unnoticed."""
        mock_get_by_name.return_value = None
        mock_skill.id = 'new-skill-id'
        mock_create.return_value = mock_skill

        template = {
            **skill_template,
            'toolkits': [{"toolkit": "Azure Devops Work Itm", "tools": [], "label": "Typo'd toolkit"}],
        }

        skill_id = create_or_update_skill(template)

        assert skill_id == mock_skill.id
        assert mock_create.call_args[0][0]['toolkits'] == []

    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.get_by_name_author_project')
    @patch('external.deployment_scripts.preconfigured_skills.SkillRepository.update')
    def test_update_preserves_existing_toolkits_when_template_toolkits_fail_to_parse(
        self, mock_update, mock_get_by_name, mock_skill, skill_template
    ):
        """A later-broken toolkits entry must not wipe the skill's already-stored toolkits, matching the
        companion_files update beside it which preserves the existing value on failure."""
        mock_get_by_name.return_value = mock_skill
        mock_update.return_value = mock_skill

        template = {**skill_template, 'toolkits': [{'not_a_valid_field': True}]}

        create_or_update_skill(template)

        call_args = mock_update.call_args[0][1]
        assert 'toolkits' not in call_args


class TestManagePreconfiguredSkills:
    """Tests for manage_preconfigured_skills function."""

    @patch('external.deployment_scripts.preconfigured_skills.create_or_update_skill')
    @patch('external.deployment_scripts.preconfigured_skills.load_skill_templates')
    def test_manage_skills_with_templates(self, mock_load_templates, mock_create_skill, skill_template):
        """Test managing skills with valid templates."""
        mock_load_templates.return_value = [skill_template]
        mock_create_skill.return_value = 'skill-id-123'

        manage_preconfigured_skills()

        mock_load_templates.assert_called_once()
        mock_create_skill.assert_called_once_with(skill_template)

    @patch('external.deployment_scripts.preconfigured_skills.load_skill_templates')
    @patch('external.deployment_scripts.preconfigured_skills.logger')
    def test_manage_skills_no_templates(self, mock_logger, mock_load_templates):
        """Test managing skills when no templates are found."""
        mock_load_templates.return_value = []

        manage_preconfigured_skills()

        mock_load_templates.assert_called_once()
        mock_logger.warning.assert_called_once_with("No skill templates found")

    @patch('external.deployment_scripts.preconfigured_skills.create_or_update_skill')
    @patch('external.deployment_scripts.preconfigured_skills.load_skill_templates')
    def test_manage_skills_with_invalid_template(self, mock_load_templates, mock_create_skill):
        """Test managing skills with template missing name."""
        invalid_template = {'description': 'No name field'}
        mock_load_templates.return_value = [invalid_template]

        manage_preconfigured_skills()

        mock_load_templates.assert_called_once()
        mock_create_skill.assert_not_called()

    @patch('external.deployment_scripts.preconfigured_skills.create_or_update_skill')
    @patch('external.deployment_scripts.preconfigured_skills.load_skill_templates')
    def test_manage_skills_creation_returns_none(self, mock_load_templates, mock_create_skill, skill_template):
        """Test managing skills when creation/update returns None (failure)."""
        mock_load_templates.return_value = [skill_template]
        mock_create_skill.return_value = None  # Indicates failure

        manage_preconfigured_skills()

        mock_load_templates.assert_called_once()
        mock_create_skill.assert_called_once_with(skill_template)


_P = 'external.deployment_scripts.preconfigured_skills'
_INLINE_FILES = [
    {
        "path": "references/guide.md",
        "mime_type": "text/markdown",
        "encoding": "text",
        "size_bytes": 5,
        "content": "hello",
    },
    {
        "path": "assets/logo.bin",
        "mime_type": "application/octet-stream",
        "encoding": "base64",
        "size_bytes": 3,
        "content": "AAEC",
    },
]
_STORED = [{"path": "references/guide.md", "storage_key": "ab12/references/guide.md", "checksum": "ff"}]


class TestCompanionFilesAreStoredAsBlobs:
    """Preconfigured skills store companion files as versioned blobs, so they can be seeded into workspaces."""

    @patch(f'{_P}.FileRepositoryFactory')
    @patch(f'{_P}.SkillService._upload_companion_files', return_value=_STORED)
    @patch(f'{_P}.SkillRepository.update')
    @patch(f'{_P}.SkillRepository.create')
    @patch(f'{_P}.SkillRepository.get_by_name_author_project', return_value=None)
    def test_create_uploads_after_the_skill_has_an_id(
        self, _get, mock_create, mock_update, mock_upload, mock_factory, mock_skill, skill_template
    ):
        mock_skill.id = 'new-id'
        mock_create.return_value = mock_skill
        mock_update.return_value = mock_skill

        assert create_or_update_skill({**skill_template, 'companion_files': _INLINE_FILES}) == 'new-id'

        assert mock_create.call_args[0][0]['companion_files'] == []
        args = mock_upload.call_args[0]
        assert args[0] == 'new-id'
        assert [p.path for p in args[1]] == ['references/guide.md', 'assets/logo.bin']
        assert args[2] is mock_factory.get_current_repository.return_value
        assert mock_upload.call_args.kwargs.get('existing_records') is None
        mock_update.assert_called_once_with('new-id', {'companion_files': _STORED})

    @patch(f'{_P}.FileRepositoryFactory')
    @patch(f'{_P}.SkillService._upload_companion_files', return_value=_STORED)
    @patch(f'{_P}.SkillRepository.update')
    @patch(f'{_P}.SkillRepository.get_by_name_author_project')
    def test_update_stores_blob_references_not_inline_content(
        self, mock_get, mock_update, mock_upload, _factory, mock_skill, skill_template
    ):
        mock_get.return_value = mock_skill
        mock_update.return_value = mock_skill

        create_or_update_skill({**skill_template, 'companion_files': _INLINE_FILES})

        assert mock_upload.call_args[0][0] == mock_skill.id
        assert mock_update.call_args[0][1]['companion_files'] == _STORED

    @patch(f'{_P}.FileRepositoryFactory')
    @patch(f'{_P}.SkillService._upload_companion_files', return_value=_STORED)
    @patch(f'{_P}.SkillRepository.update')
    @patch(f'{_P}.SkillRepository.get_by_name_author_project')
    def test_update_passes_the_stored_records_so_unchanged_files_are_not_rewritten(
        self, mock_get, mock_update, mock_upload, _factory, mock_skill, skill_template
    ):
        mock_skill.companion_files = _STORED
        mock_get.return_value = mock_skill
        mock_update.return_value = mock_skill

        create_or_update_skill({**skill_template, 'companion_files': _INLINE_FILES})

        assert mock_upload.call_args.kwargs['existing_records'] is _STORED

    @patch(f'{_P}.FileRepositoryFactory')
    @patch(f'{_P}.SkillService._upload_companion_files', side_effect=RuntimeError('storage down'))
    @patch(f'{_P}.SkillRepository.update')
    @patch(f'{_P}.SkillRepository.get_by_name_author_project')
    def test_an_upload_failure_keeps_the_existing_files_and_does_not_fail_startup(
        self, mock_get, mock_update, _upload, _factory, mock_skill, skill_template
    ):
        mock_get.return_value = mock_skill
        mock_update.return_value = mock_skill

        assert create_or_update_skill({**skill_template, 'companion_files': _INLINE_FILES}) == mock_skill.id

        assert 'companion_files' not in mock_update.call_args[0][1]

    @patch(f'{_P}.SkillService._upload_companion_files')
    @patch(f'{_P}.SkillRepository.update')
    @patch(f'{_P}.SkillRepository.get_by_name_author_project')
    def test_a_template_without_files_uploads_nothing_and_clears_stale_files(
        self, mock_get, mock_update, mock_upload, mock_skill, skill_template
    ):
        mock_get.return_value = mock_skill
        mock_update.return_value = mock_skill

        create_or_update_skill(skill_template)

        mock_upload.assert_not_called()
        assert mock_update.call_args[0][1]['companion_files'] == []


class TestAdoWorkItemFieldsTemplate:
    """Tests for the azure-devops-work-item-fields preconfigured skill template."""

    TEMPLATE_PATH = Path(__file__).resolve().parents[3] / "config/templates/skill/azure-devops-work-item-fields.yaml"

    @pytest.fixture
    def template(self):
        with self.TEMPLATE_PATH.open(encoding="utf-8") as f:
            return yaml.safe_load(f)

    def test_template_declares_the_ado_work_item_toolkit(self, template):
        assert template["name"] == "azure-devops-work-item-fields"
        assert ToolKitDetails(**template["toolkits"][0]).toolkit == ToolSet.AZURE_DEVOPS_WORK_ITEM

    def test_template_toolkit_enables_every_tool_of_the_real_ado_work_item_toolkit(self, template):
        """A merged toolkit entry with no tools adds the category but no callable tool."""
        declared = {tool.name for tool in ToolKitDetails(**template["toolkits"][0]).tools}
        expected = {tool.name for tool in AzureDevOpsWorkItemToolkitUI().tools}

        assert declared == expected

    def test_content_is_the_full_field_table_not_a_small_partial_list(self, template):
        # Markdown table rows, discounting the header separator row.
        assert template["content"].count("\n|") - 1 > 20

    @patch(f'{_P}.SkillRepository.get_by_name_author_project')
    @patch(f'{_P}.SkillRepository.create')
    def test_create_or_update_skill_passes_the_template_toolkits_through(
        self, mock_create, mock_get_by_name, mock_skill, template
    ):
        mock_get_by_name.return_value = None
        mock_skill.id = 'ado-fields-skill-id'
        mock_create.return_value = mock_skill

        create_or_update_skill(template)

        assert mock_create.call_args[0][0]['toolkits'][0].toolkit == ToolSet.AZURE_DEVOPS_WORK_ITEM
