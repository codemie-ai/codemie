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

from __future__ import annotations

from datetime import datetime, timedelta

from codemie.rest_api.models.cohort import KIND_CUSTOM, KIND_PREDEFINED, Cohort, CohortStatus
from codemie.rest_api.models.user_management import UserEnrichment
from codemie.service.cohort.cohort_key import predefined_id
from codemie.service.cohort.cohort_membership import user_cohorts

NOW = datetime(2026, 1, 1, 12, 0, 0)


def _cohort(cid, name, status=CohortStatus.READY.value, age_min=0):
    return Cohort(id=cid, name=name, status=status, created_at=NOW - timedelta(minutes=age_min))


def test_ready_custom_cohort_with_assignment_carries_models():
    items = user_cohorts([_cohort("c1", "Alpha")], None, {(KIND_CUSTOM, "c1", None): ["m1"]}, 15, NOW)

    assert [(i.id, i.type, i.models) for i in items] == [("c1", KIND_CUSTOM, ["m1"])]


def test_unassigned_cohort_has_models_none():
    items = user_cohorts([_cohort("c1", "Alpha")], None, {}, 15, NOW)

    assert items[0].models is None


def test_creating_past_timeout_and_failed_are_excluded():
    custom = [
        _cohort("old", "Old", CohortStatus.CREATING.value, age_min=30),
        _cohort("fresh", "Fresh", CohortStatus.CREATING.value, age_min=1),
        _cohort("bad", "Bad", CohortStatus.FAILED.value),
    ]

    assert user_cohorts(custom, None, {}, 15, NOW) == []


def test_predefined_derived_from_enrichment_skipping_blank_attributes():
    enrichment = UserEnrichment(email="a@x.com", user_id="u", country="PL", job_title="  ", primary_skill=None)
    assignments = {(KIND_PREDEFINED, "country", "PL"): ["m2"]}

    items = user_cohorts([], enrichment, assignments, 15, NOW)

    assert [(i.id, i.name, i.type, i.models) for i in items] == [
        (predefined_id("country", "PL"), "PL", KIND_PREDEFINED, ["m2"])
    ]


def test_items_sorted_by_name_then_id():
    enrichment = UserEnrichment(email="a@x.com", user_id="u", country="Beta")

    items = user_cohorts([_cohort("c2", "alpha"), _cohort("c1", "Zed")], enrichment, {}, 15, NOW)

    assert [i.name for i in items] == ["alpha", "Beta", "Zed"]
