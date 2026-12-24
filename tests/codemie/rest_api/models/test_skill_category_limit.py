# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""The 3-category limit on skill requests counts distinct ids, not the raw list."""

import pytest
from pydantic import ValidationError

from codemie.rest_api.models.skill import PublishToMarketplaceRequest, SkillCreateRequest, SkillUpdateRequest


def _create(categories: list[str]) -> SkillCreateRequest:
    return SkillCreateRequest(
        name="test-skill",
        description="A valid skill description.",
        content="x" * 200,
        project="demo",
        categories=categories,
    )


def _update(categories: list[str]) -> SkillUpdateRequest:
    return SkillUpdateRequest(categories=categories)


def _publish(categories: list[str]) -> PublishToMarketplaceRequest:
    return PublishToMarketplaceRequest(categories=categories)


@pytest.mark.parametrize("build", [_create, _update, _publish])
class TestSkillCategoryLimitCountsDistinctIds:
    def test_repeated_id_beyond_limit_is_accepted_once(self, build):
        assert build(["a", "a", "a", "a"]).categories == ["a"]

    def test_duplicates_dropped_keeping_first_order(self, build):
        assert build(["b", "a", "b", "a"]).categories == ["b", "a"]

    def test_three_distinct_ids_accepted(self, build):
        assert build(["a", "b", "c"]).categories == ["a", "b", "c"]

    def test_four_distinct_ids_rejected(self, build):
        with pytest.raises(ValidationError) as exc_info:
            build(["a", "b", "c", "d"])
        assert "Maximum 3 categories allowed" in str(exc_info.value)
