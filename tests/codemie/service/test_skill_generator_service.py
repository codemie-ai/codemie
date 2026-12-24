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

"""Tests for how the skill generator reads and applies the platform category list."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.rest_api.models.assistant_generator import RecommendationAction
from codemie.rest_api.models.category import Category
from codemie.rest_api.models.skill import MAX_CATEGORIES_PER_SKILL
from codemie.service.skill_generator_service import SkillGeneratorService
from codemie.templates.agents import skill_generator_prompt

MODULE = "codemie.service.skill_generator_service"

SNAPSHOT = [
    {"id": "engineering", "name": "Engineering", "description": "Software engineering"},
    {"id": "quality-assurance", "name": "Quality Assurance", "description": "Testing"},
    {"id": "architecture", "name": "Architecture", "description": None},
    {"id": "knowledge-management", "name": "Knowledge Management", "description": "Docs"},
]
PLATFORM = [Category(id=c["id"], name=c["name"], description=c["description"]) for c in SNAPSHOT]


@pytest.fixture
def platform_categories():
    with patch(f"{MODULE}.category_service.get_categories", return_value=PLATFORM) as get_categories:
        yield get_categories


class TestValidateCategories:
    def test_keeps_only_snapshot_ids_in_order(self):
        result = SkillGeneratorService._validate_categories(["architecture", "development", "engineering"], SNAPSHOT)

        assert result == ["architecture", "engineering"]

    def test_caps_at_the_per_skill_limit(self):
        ids = [c["id"] for c in SNAPSHOT]

        result = SkillGeneratorService._validate_categories(ids, SNAPSHOT)

        assert len(ids) > MAX_CATEGORIES_PER_SKILL
        assert result == ids[:MAX_CATEGORIES_PER_SKILL]

    def test_a_repeated_id_counts_once(self):
        result = SkillGeneratorService._validate_categories(["engineering", "engineering", "architecture"], SNAPSHOT)

        assert result == ["engineering", "architecture"]

    def test_an_old_enum_value_is_dropped(self):
        assert SkillGeneratorService._validate_categories(["development", "code_review"], SNAPSHOT) == []

    def test_empty_snapshot_keeps_nothing(self):
        assert SkillGeneratorService._validate_categories(["engineering"], []) == []


class TestGenerateSkillDetails:
    def _generate(self, llm_categories):
        response = MagicMock()
        response.name = "my-skill"
        response.description = "desc"
        response.instructions = "instructions"
        response.categories = llm_categories
        response.toolkits = []

        chain = MagicMock()
        chain.invoke.return_value = response
        llm = MagicMock()
        llm.with_structured_output.return_value = chain

        with (
            patch(f"{MODULE}.get_llm_by_credentials", return_value=llm),
            patch(f"{MODULE}.get_project_for_metric", return_value="proj"),
            patch(f"{MODULE}.emit_llm_token_metric"),
            patch(f"{MODULE}.request_summary_manager"),
            patch(f"{MODULE}.SKILL_GENERATOR_TEMPLATE_WITHOUT_TOOLS") as template,
        ):
            template.__or__ = lambda self, other: chain
            result = SkillGeneratorService.generate_skill_details(
                text="Build a skill", user=MagicMock(), llm_model="m", include_tools=False, request_id="req"
            )
        return result, chain

    def test_reads_the_platform_list_once_and_puts_it_in_the_prompt(self, platform_categories):
        _result, chain = self._generate(["engineering"])

        platform_categories.assert_called_once_with()
        rendered = chain.invoke.call_args.args[0]["categories"]
        for category in SNAPSHOT:
            assert category["id"] in rendered
            assert category["name"] in rendered
        assert "Software engineering" in rendered

    def test_response_keeps_only_platform_ids(self, platform_categories):
        result, _chain = self._generate(["architecture", "development", "engineering", "quality-assurance", "x"])

        assert result.categories == ["architecture", "engineering", "quality-assurance"]


class TestRefineSkillDetails:
    def _refine(self, recommended):
        field = SimpleNamespace(name="categories", recommended=recommended, action=RecommendationAction.Change)
        result = SimpleNamespace(fields=[field], toolkits=[], context=[])
        chain = MagicMock()
        chain.invoke_with_model.return_value = result

        with (
            patch("codemie.service.assistant_generator_service.PromptGeneratorChain") as chain_cls,
            patch(f"{MODULE}.get_project_for_metric", return_value="proj"),
            patch(f"{MODULE}.emit_llm_token_metric"),
            patch(f"{MODULE}.request_summary_manager"),
        ):
            chain_cls.from_prompt_template.return_value = chain
            SkillGeneratorService.refine_skill_details(user=MagicMock(), request_id="req", name="my-skill")
        return field, chain

    def test_reads_the_platform_list_once_and_puts_it_in_the_prompt(self, platform_categories):
        _field, chain = self._refine(["engineering"])

        platform_categories.assert_called_once_with()
        rendered = chain.invoke_with_model.call_args.args[1]["categories"]
        assert "quality-assurance" in rendered
        assert "Quality Assurance" in rendered

    def test_recommended_categories_are_checked_against_the_same_list(self, platform_categories):
        field, _chain = self._refine(["engineering", "development", "architecture"])

        assert field.recommended == ["engineering", "architecture"]

    def test_a_single_recommended_string_is_wrapped_and_checked(self, platform_categories):
        field, _chain = self._refine("engineering")

        assert field.recommended == ["engineering"]


def test_prompt_examples_use_platform_ids():
    source = Path(skill_generator_prompt.__file__).read_text(encoding="utf-8")

    assert source.count('categories=["engineering", "quality-assurance"]') == 2
    assert "code_review" not in source
