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

"""Synchronous reader: the model list a user's cohorts restrict them to (intersection), or None when unlimited."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie.rest_api.models.cohort import Cohort, CohortMember, CohortModelAssignment
from codemie.rest_api.models.user_management import UserDB, UserEnrichment
from codemie.service.cohort.cohort_membership import user_cohorts


@dataclass(frozen=True)
class CohortLimit:
    """The models a user's cohorts allow (their intersection) and each limiting cohort's default model in cohort
    order (name, then id)."""

    models: frozenset[str]
    defaults: tuple[str, ...] = ()


def cohort_list_for_user(user_id: str) -> CohortLimit | None:
    """Intersection of the non-None model lists over the user's cohorts, with their defaults; None when no
    cohort limits the user.

    Raises on database errors: the caller decides how to degrade.
    """
    with Session(PostgresClient.get_engine()) as session:
        if not session.execute(select(select(CohortModelAssignment.id).limit(1).exists())).scalar():
            return None
        rows = session.execute(select(CohortModelAssignment)).scalars().all()
        assignments = {(a.kind, a.key_a, a.key_b): a.models for a in rows}
        defaults = {(a.kind, a.key_a, a.key_b): a.default_model for a in rows}
        email = session.execute(select(UserDB.email).where(UserDB.id == user_id)).scalar()
        custom = []
        if email:
            custom = (
                session.execute(
                    select(Cohort)
                    .join(CohortMember, CohortMember.cohort_id == Cohort.id)
                    .where(CohortMember.email == email.strip().lower())
                )
                .scalars()
                .all()
            )
        enrichment = session.execute(select(UserEnrichment).where(UserEnrichment.user_id == user_id)).scalars().first()
        items = user_cohorts(custom, enrichment, assignments, config.COHORT_CREATION_TIMEOUT_MINUTES, defaults=defaults)
    limiting = [i for i in items if i.models is not None]
    if not limiting:
        return None
    return CohortLimit(
        models=frozenset.intersection(*(frozenset(i.models) for i in limiting)),
        defaults=tuple(i.default_model for i in limiting if i.default_model),
    )
