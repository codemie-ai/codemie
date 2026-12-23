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

"""Pure cohort membership rules: which cohorts a user is in, what models each one allows and its default."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from codemie.repository.user_enrichment_repository import COHORT_ATTRIBUTES
from codemie.rest_api.models.cohort import KIND_CUSTOM, KIND_PREDEFINED, Cohort, CohortStatus
from codemie.rest_api.models.user_management import UserEnrichment
from codemie.service.cohort.cohort_key import predefined_id

INTERRUPTED_REASON = "interrupted"
DEFAULT_CREATION_TIMEOUT_MINUTES = 15


@dataclass
class UserCohortItem:
    id: str
    name: str
    type: str  # "custom" or "predefined"
    models: list[str] | None
    default_model: str | None = None


def effective_status(
    cohort: Cohort,
    now: datetime | None = None,
    timeout_minutes: int = DEFAULT_CREATION_TIMEOUT_MINUTES,
) -> tuple[str, str | None]:
    """(status, failure_reason) as readers must see it: Creating older than the timeout reads Failed."""
    if cohort.status == CohortStatus.CREATING.value:
        created = cohort.created_at
        if created is not None and (now or datetime.now(UTC).replace(tzinfo=None)) - created > timedelta(
            minutes=timeout_minutes
        ):
            return CohortStatus.FAILED.value, INTERRUPTED_REASON
    return cohort.status, cohort.failure_reason


def user_cohorts(  # noqa: PLR0913  # the membership sources plus the clock
    custom: Iterable[Cohort],
    enrichment: UserEnrichment | None,
    assignments: dict[tuple[str, str, str | None], list[str]],
    timeout_minutes: int,
    now: datetime | None = None,
    *,
    defaults: dict[tuple[str, str, str | None], str | None] | None = None,
) -> list[UserCohortItem]:
    """Ready custom cohorts plus predefined ones from non-blank enrichment values, sorted by (name, id).

    A cohort without an assignment carries models=None; defaults maps an assignment key to its default model.
    """
    defaults = defaults or {}
    items = [
        UserCohortItem(
            c.id,
            c.name,
            KIND_CUSTOM,
            assignments.get((KIND_CUSTOM, c.id, None)),
            defaults.get((KIND_CUSTOM, c.id, None)),
        )
        for c in custom
        if effective_status(c, now, timeout_minutes)[0] == CohortStatus.READY.value
    ]
    if enrichment is not None:
        for attribute in COHORT_ATTRIBUTES:
            value = getattr(enrichment, attribute)
            if value and value.strip():
                items.append(
                    UserCohortItem(
                        predefined_id(attribute, value),
                        value,
                        KIND_PREDEFINED,
                        assignments.get((KIND_PREDEFINED, attribute, value)),
                        defaults.get((KIND_PREDEFINED, attribute, value)),
                    )
                )
    items.sort(key=lambda i: (i.name.casefold(), i.id))
    return items
