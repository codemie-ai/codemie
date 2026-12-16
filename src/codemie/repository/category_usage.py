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

Counts assistants, workflows and non-deleted hosted applications, split into
marketplace (is_global is true) and project (everything else, including NULL).
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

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

    @property
    def total(self) -> int:
        return (
            self.marketplace_assistants
            + self.project_assistants
            + self.marketplace_workflows
            + self.project_workflows
            + self.marketplace_hosted_apps
            + self.project_hosted_apps
        )

    def as_counts(self) -> dict[str, int]:
        """Repository/service dict form: six counts plus total_usage_count."""
        return {
            "marketplace_assistants_count": self.marketplace_assistants,
            "project_assistants_count": self.project_assistants,
            "marketplace_workflow_count": self.marketplace_workflows,
            "project_workflow_count": self.project_workflows,
            "marketplace_hosted_app_count": self.marketplace_hosted_apps,
            "project_hosted_app_count": self.project_hosted_apps,
            "total_usage_count": self.total,
        }


def _in_use(model: type[SQLModel], category_ids: Sequence[str], live_only: bool) -> ColumnElement[bool]:
    """The one rule for "this item uses one of these categories", shared by the counts and the names.

    ``?|`` is served by the GIN index on ``categories``; ``live_only`` leaves out soft-deleted items."""
    used = model.categories.has_any(array(list(category_ids)))
    if live_only:
        used = used & model.deleted_at.is_(None)
    return used


def _sources() -> tuple[tuple[type[SQLModel], bool, str, str, str], ...]:
    """(model, live_only, kind, marketplace attr, project attr) for every entity type that uses categories."""
    # Local imports: models import this package indirectly (circular-import risk)
    from codemie.core.workflow_models import WorkflowConfig
    from codemie.rest_api.models.assistant import Assistant
    from codemie.rest_api.models.hosted_application import HostedApplications

    return (
        (Assistant, False, "assistants", "marketplace_assistants", "project_assistants"),
        (WorkflowConfig, False, "workflows", "marketplace_workflows", "project_workflows"),
        (HostedApplications, True, "hosted_apps", "marketplace_hosted_apps", "project_hosted_apps"),
    )


def _grouped_counts(
    session: Session, model: type[SQLModel], category_ids: Sequence[str], live_only: bool = False
) -> Sequence[Any]:
    """One grouped query: (category_id, marketplace_count, project_count) for a model.

    The inner select keeps only items that use one of the categories (index-served), and the outer
    ``IN`` keeps only the asked categories of those items. The unnested rows are distinct per item,
    so an item that lists the same category twice counts once."""
    unnested = (
        select(
            model.id.label("item_id"),
            func.jsonb_array_elements_text(model.categories).label("category_id"),
            model.is_global.label("is_global"),
        )
        .select_from(model)
        .where(_in_use(model, category_ids, live_only))
        .distinct()
    )
    sub = unnested.subquery()
    is_marketplace = sub.c.is_global.is_(True)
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
    """Count usage for the given categories (three queries in total, any number of ids)."""
    result = {cid: CategoryUsage() for cid in category_ids}
    if not category_ids:
        return result

    for model, live_only, _kind, marketplace_attr, project_attr in _sources():
        for category_id, marketplace, project in _grouped_counts(session, model, category_ids, live_only):
            usage = result.get(category_id)
            if usage is not None:
                setattr(usage, marketplace_attr, int(marketplace or 0))
                setattr(usage, project_attr, int(project or 0))
    return result


def category_usage_names(
    session: Session, category_id: str, kinds: Collection[str], limit: int
) -> dict[str, list[str]]:
    """Names of the items of each asked kind that use a category, by the same rule as the counts.

    ``kinds`` are "assistants", "workflows" and "hosted_apps"; at most ``limit`` names per kind, by name."""
    names: dict[str, list[str]] = {}
    for model, live_only, kind, _marketplace_attr, _project_attr in _sources():
        if kind not in kinds:
            continue
        query = select(model.name).where(_in_use(model, [category_id], live_only)).order_by(model.name).limit(limit)
        names[kind] = list(session.exec(query).all())
    return names
