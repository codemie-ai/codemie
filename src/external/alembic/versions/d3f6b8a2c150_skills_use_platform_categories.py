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

"""Skills store platform category ids instead of the old skill category enum values (EPMCDME-19224).

Every skill's `categories` array is rewritten once: an id already on the platform list stays, an old enum value
is mapped to its platform category, anything else becomes "Other". A target is found by id, else by its default
name (an admin may have recreated it under another id; `ix_categories_name` is unique), else inserted with its
default id and name, else "Other". "Talent Acquisition" and "Other" are always ensured; any other target is only
created when a skill uses it. Rows whose `categories` is not a JSON array are left alone.

The change is one-way: the old values are not kept, so downgrade is a no-op, and a release that still reads the
enum must not serve together with this one. Take a database backup before upgrading.

Revision ID: d3f6b8a2c150
Revises: d2a9f4c17b35
"""

import json
from datetime import UTC, datetime
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d3f6b8a2c150"
down_revision: Union[str, None] = "d2a9f4c17b35"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_FALLBACK = "other"

# Default id -> default name of every category a skill may be mapped to: the 18 rows of
# config/categories/assistant-categories.yaml plus the two the old enum had no row for.
_SEED: dict[str, str] = {
    "migration-modernization": "Migration & Modernization",
    "support": "Support",
    "business-analysis": "Business Analysis",
    "product-management": "Product management",
    "data-analytics": "Data Analytics",
    "engineering": "Engineering",
    "quality-assurance": "Quality Assurance",
    "devops": "DevOps",
    "security": "Security",
    "compliance": "Compliance",
    "project-management": "Project Management",
    "customer-experience": "Customer Experience",
    "monitoring-alerts": "Monitoring & Alerts",
    "ui-ux-design": "UI/UX Design",
    "knowledge-management": "Knowledge Management",
    "training": "Training",
    "architecture": "Architecture",
    "presales": "Presales",
    "talent-acquisition": "Talent Acquisition",
    "other": "Other",
}

# Old skill category enum value -> default id of the platform category that replaces it.
_MAPPING: dict[str, str] = {
    "development": "engineering",
    "testing": "quality-assurance",
    "code_review": "quality-assurance",
    "data_analysis": "data-analytics",
    "documentation": "knowledge-management",
    "interview": "talent-acquisition",
    "talent_acquisition": "talent-acquisition",
    "other": "other",
    # The other 18 values keep their name, with "-" for "_"
    **{
        value: value.replace("_", "-")
        for value in (
            "engineering",
            "quality_assurance",
            "devops",
            "security",
            "compliance",
            "monitoring_alerts",
            "architecture",
            "ui_ux_design",
            "data_analytics",
            "project_management",
            "product_management",
            "business_analysis",
            "migration_modernization",
            "support",
            "customer_experience",
            "knowledge_management",
            "training",
            "presales",
        )
    },
}


class _Categories:
    """The platform category table as the migration sees it: ids on the list, and default id -> actual id."""

    def __init__(self, bind: sa.engine.Connection):
        self._bind = bind
        self._ids: set[str] = {row[0] for row in bind.execute(sa.text("SELECT id FROM categories"))}
        self._targets: dict[str, str] = {}

    def on_list(self, category_id: str) -> bool:
        return category_id in self._ids

    def target(self, default_id: str) -> str:
        """The platform category standing for a default id: by id, else by default name, else a new row."""
        if default_id in self._targets:
            return self._targets[default_id]
        found = self._by_id(default_id) or self._by_name(_SEED[default_id])
        if found is None:
            now = datetime.now(UTC)
            self._bind.execute(
                sa.text(
                    "INSERT INTO categories (id, name, description, date, update_date) "
                    "VALUES (:id, :name, '', :now, :now) ON CONFLICT DO NOTHING"
                ),
                {"id": default_id, "name": _SEED[default_id], "now": now},
            )
            found = self._by_name(_SEED[default_id])
        if found is None:
            raise RuntimeError(f"Could not find or create the category '{_SEED[default_id]}'")
        self._ids.add(found)
        self._targets[default_id] = found
        return found

    def _by_id(self, category_id: str) -> str | None:
        return category_id if category_id in self._ids else None

    def _by_name(self, name: str) -> str | None:
        row = self._bind.execute(sa.text("SELECT id FROM categories WHERE name = :name"), {"name": name}).first()
        return row[0] if row else None

    def resolve(self, value: str) -> str:
        """The platform id a stored skill category value becomes."""
        if self.on_list(value):
            return value
        return self.target(_MAPPING.get(value, _FALLBACK))


def _migrate_skill_categories(bind: sa.engine.Connection) -> None:
    categories = _Categories(bind)
    # Always present, used or not
    categories.target("talent-acquisition")
    categories.target(_FALLBACK)

    rows = bind.execute(sa.text("SELECT id, categories FROM skills WHERE jsonb_typeof(categories) = 'array'")).all()
    for skill_id, stored in rows:
        resolved = list(dict.fromkeys(categories.resolve(value) for value in stored if isinstance(value, str)))
        if resolved != stored:
            bind.execute(
                sa.text("UPDATE skills SET categories = CAST(:categories AS jsonb) WHERE id = :id"),
                {"categories": json.dumps(resolved), "id": skill_id},
            )


def upgrade() -> None:
    _migrate_skill_categories(op.get_bind())


def downgrade() -> None:
    # One-way: the old enum values are not kept, and the categories the upgrade created are ordinary rows now.
    pass
