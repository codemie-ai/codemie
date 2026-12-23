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

"""Cohort tables: a named set of user emails, plus the models assigned to a cohort."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import Enum
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy import Column
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field as SQLField, SQLModel

SCHEMA = "codemie"
KIND_CUSTOM = "custom"
KIND_PREDEFINED = "predefined"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class CohortStatus(str, Enum):
    CREATING = "Creating"
    FAILED = "Failed"
    READY = "Ready"


class Cohort(SQLModel, table=True):
    __tablename__ = "cohort"
    __table_args__ = (sa.Index("ux_cohort_name_lower", sa.text("lower(name)"), unique=True), {"schema": SCHEMA})

    id: str = SQLField(default_factory=lambda: str(uuid4()), primary_key=True)
    name: str = SQLField(nullable=False)
    status: str = SQLField(default=CohortStatus.CREATING.value, nullable=False)
    failure_reason: str | None = SQLField(default=None)
    member_count: int = SQLField(default=0, nullable=False)
    created_at: datetime = SQLField(default_factory=_now, nullable=False)
    updated_at: datetime = SQLField(default_factory=_now, nullable=False)


class CohortMember(SQLModel, table=True):
    __tablename__ = "cohort_member"
    __table_args__ = {"schema": SCHEMA}

    cohort_id: str = SQLField(
        sa_column=Column(
            sa.String, sa.ForeignKey(f"{SCHEMA}.cohort.id", ondelete="CASCADE"), primary_key=True, nullable=False
        )
    )
    email: str = SQLField(sa_column=Column(sa.String, primary_key=True, nullable=False, index=True))


class CohortModelAssignment(SQLModel, table=True):
    """Models assigned to a cohort, with its default model. Custom cohort: key_a is the cohort id, key_b is NULL.

    Predefined cohort: key_a is the attribute and key_b its value (stored only here).
    Uniqueness is the index on (kind, key_a, coalesce(key_b, '')), see the migration.
    """

    __tablename__ = "cohort_model_assignment"
    __table_args__ = (
        sa.Index(
            "uq_cohort_model_assignment_key",
            "kind",
            "key_a",
            sa.func.coalesce(sa.column("key_b"), ""),
            unique=True,
        ),
        {"schema": SCHEMA},
    )

    id: str = SQLField(default_factory=lambda: str(uuid4()), primary_key=True)
    kind: str = SQLField(nullable=False)
    key_a: str = SQLField(nullable=False)
    key_b: str | None = SQLField(default=None)
    models: list[str] = SQLField(
        default_factory=list,
        sa_column=Column(sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False),
    )
    default_model: str | None = SQLField(default=None)
    updated_at: datetime = SQLField(default_factory=_now, nullable=False)
