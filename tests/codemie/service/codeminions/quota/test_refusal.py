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

"""quota_refusal: the one monthly-quota rule shared by admission and enforcement."""

from datetime import UTC, datetime

import pytest
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_quota_repository import add_usage
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.service.codeminions.quota.policy import limits_for
from codemie.service.codeminions.quota.refusal import quota_refusal, quota_refusal_safe
from codemie.service.codeminions.sessions.refusals import MemberQuota, ProjectQuota
from tests.codemie.sqlite_harness import constrained_sqlite_engine

MONTH = datetime(2026, 12, 1, tzinfo=UTC)
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
LIMITS = limits_for("demo")


@pytest.fixture
def db():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=[CodeMinionsComputeUsage.__table__])
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def _use(db, user, seconds):
    add_usage(db, "demo", user, MONTH, "standard", seconds)
    db.commit()


@pytest.mark.parametrize("delta,expected", [(-1, None), (0, ProjectQuota), (1, ProjectQuota)])
def test_project_scope_refuses_at_and_above_the_limit(db, delta, expected):
    _use(db, "other", LIMITS.project_compute_seconds + delta)

    result = quota_refusal(db, "demo", "me", NOW)

    assert (result is None) if expected is None else isinstance(result, expected)


@pytest.mark.parametrize("delta,expected", [(-1, None), (0, MemberQuota), (1, MemberQuota)])
def test_member_scope_refuses_at_and_above_the_limit(db, delta, expected):
    _use(db, "me", LIMITS.member_compute_seconds + delta)

    result = quota_refusal(db, "demo", "me", NOW)

    assert (result is None) if expected is None else isinstance(result, expected)


def test_other_members_usage_does_not_exhaust_the_member_scope(db):
    _use(db, "other", LIMITS.member_compute_seconds)

    assert quota_refusal(db, "demo", "me", NOW) is None


def test_an_unknown_size_row_raises_for_admission_and_is_skipped_for_a_sweep(db):
    add_usage(db, "demo", "me", MONTH, "gone", 10.0)
    db.commit()

    with pytest.raises(ValueError, match="gone"):
        quota_refusal(db, "demo", "me", NOW)
    assert quota_refusal_safe(db, "demo", "me", NOW) is None
