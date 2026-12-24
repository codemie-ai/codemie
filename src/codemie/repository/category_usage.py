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
Single source of truth for how many entities use a category.

Counts assistants, workflows, non-deleted hosted applications and skills, split into
marketplace and project (everything else, including NULL). Each source says what marketplace means for
it: ``is_global`` is true for assistants, workflows and hosted applications, ``visibility`` is public
for skills (a private skill is a project skill).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple

from sqlalchemy import ColumnElement
from sqlalchemy.dialects.postgresql import array
from sqlmodel import Session, SQLModel, case, func, select


@dataclass
class CategoryUsage:
    """Usage counts of one category."""

    marketplace_assistants: int = 0
    project_assistants: int = 0
    marketplace_workflows: int = 0
    project_workflows: int = 0
    marketplace_hosted_apps: int = 0
    project_hosted_apps: int = 0
    marketplace_skills: int = 0
    project_skills: int = 0

    @property
    def total(self) -> int:
        return (
            self.marketplace_assistants
            + self.project_assistants
            + self.marketplace_workflows
            + self.project_workflows
            + self.marketplace_hosted_apps
            + self.project_hosted_apps
            + self.marketplace_skills
            + self.project_skills
        )

    def as_counts(self) -> dict[str, int]:
        """Repository/service dict form: eight counts plus total_usage_count."""
        return {
            "marketplace_assistants_count": self.marketplace_assistants,
            "project_assistants_count": self.project_assistants,
            "marketplace_workflow_count": self.marketplace_workflows,
            "project_workflow_count": self.project_workflows,
            "marketplace_hosted_app_count": self.marketplace_hosted_apps,
            "project_hosted_app_count": self.project_hosted_apps,
            "marketplace_skill_count": self.marketplace_skills,
            "project_skill_count": self.project_skills,
            "total_usage_count": self.total,
        }


class _Source(NamedTuple):
    """One entity type that uses categories, and how its items split into marketplace and project."""

    model: type[SQLModel]
    live_only: bool
    kind: str
    marketplace: ColumnElement[bool]
    marketplace_attr: str
    project_attr: str


def _in_use(model: type[SQLModel], category_ids: Sequence[str], live_only: bool) -> ColumnElement[bool]:
    """The one rule for "this item uses one of these categories", shared by the counts and the names.

    ``?|`` is served by the GIN index on ``categories``; ``live_only`` leaves out soft-deleted items.
    Only array values are read: a JSON null or a scalar is not a category list (and cannot be unnested)."""
    used = (func.jsonb_typeof(model.categories) == "array") & model.categories.has_any(array(list(category_ids)))
    if live_only:
        used = used & model.deleted_at.is_(None)
    return used


def _sources() -> tuple[_Source, ...]:
    """Every entity type that uses categories, each with its own "is in the marketplace" expression."""
    # Local imports: models import this package indirectly (circular-import risk)
    from codemie.core.workflow_models import WorkflowConfig
    from codemie.rest_api.models.assistant import Assistant
    from codemie.rest_api.models.hosted_application import HostedApplications
    from codemie.rest_api.models.skill import Skill, SkillVisibility

    return (
        _Source(
            Assistant,
            False,
            "assistants",
            Assistant.is_global.is_(True),
            "marketplace_assistants",
            "project_assistants",
        ),
        _Source(
            WorkflowConfig,
            False,
            "workflows",
            WorkflowConfig.is_global.is_(True),
            "marketplace_workflows",
            "project_workflows",
        ),
        _Source(
            HostedApplications,
            True,
            "hosted_apps",
            HostedApplications.is_global.is_(True),
            "marketplace_hosted_apps",
            "project_hosted_apps",
        ),
        _Source(
            Skill, False, "skills", Skill.visibility == SkillVisibility.PUBLIC, "marketplace_skills", "project_skills"
        ),
    )


def _grouped_counts(session: Session, source: _Source, category_ids: Sequence[str]) -> Sequence[Any]:
    """One grouped query: (category_id, marketplace_count, project_count) for a model.

    The inner select keeps only items that use one of the categories (index-served), and the outer
    ``IN`` keeps only the asked categories of those items. The unnested rows are distinct per item,
    so an item that lists the same category twice counts once."""
    model = source.model
    unnested = (
        select(
            model.id.label("item_id"),
            func.jsonb_array_elements_text(model.categories).label("category_id"),
            source.marketplace.label("is_marketplace"),
        )
        .select_from(model)
        .where(_in_use(model, category_ids, source.live_only))
        .distinct()
    )
    sub = unnested.subquery()
    is_marketplace = sub.c.is_marketplace
    query = (
        select(
            sub.c.category_id,
            func.sum(case((is_marketplace, 1), else_=0)),
            func.sum(case((is_marketplace, 0), else_=1)),
        )
        .where(sub.c.category_id.in_(category_ids))
        .group_by(sub.c.category_id)
    )
    return session.exec(query).all()


def count_category_usage(session: Session, category_ids: list[str]) -> dict[str, CategoryUsage]:
    """Count usage for the given categories (four queries in total, any number of ids)."""
    result = {cid: CategoryUsage() for cid in category_ids}
    if not category_ids:
        return result

    for source in _sources():
        for category_id, marketplace, project in _grouped_counts(session, source, category_ids):
            usage = result.get(category_id)
            if usage is not None:
                setattr(usage, source.marketplace_attr, int(marketplace or 0))
                setattr(usage, source.project_attr, int(project or 0))
    return result


def category_usage_names(
    session: Session, category_id: str, kinds: Collection[str], limit: int
) -> dict[str, list[str]]:
    """Names of the items of each asked kind that use a category, by the same rule as the counts.

    ``kinds`` are "assistants", "workflows", "hosted_apps" and "skills"; at most ``limit`` names per kind, by name."""
    names: dict[str, list[str]] = {}
    for source in _sources():
        if source.kind not in kinds:
            continue
        model = source.model
        query = (
            select(model.name).where(_in_use(model, [category_id], source.live_only)).order_by(model.name).limit(limit)
        )
        names[source.kind] = list(session.exec(query).all())
    return names
