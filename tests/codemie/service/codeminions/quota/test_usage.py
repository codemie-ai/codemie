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

"""The one usage reader: stored plain seconds, multiplied by the size's compute coefficient at read time, per
(project, user) for the UTC month."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlmodel import Session, SQLModel

from codemie.repository.codeminions_quota_repository import add_usage
from codemie.rest_api.models.codeminions_quota import CodeMinionsComputeUsage
from codemie.service.codeminions.quota.policy import SizeFactors
from codemie.service.codeminions.quota.usage import usage_per_member
from tests.codemie.sqlite_harness import constrained_sqlite_engine

MONTH = datetime(2026, 12, 1, tzinfo=UTC)
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
LOOKUP = "codemie.service.codeminions.quota.usage.size_factors"


@pytest.fixture
def db():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=[CodeMinionsComputeUsage.__table__])
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def _add(db, project, user, seconds, *, size="standard", month=MONTH):
    add_usage(db, project, user, month, size, seconds)
    db.commit()


def test_sums_sizes_per_project_and_user_for_the_month_of_now(db):
    _add(db, "a", "u1", 100)
    _add(db, "a", "u1", 50, size="large")
    _add(db, "a", "u2", 10)
    _add(db, "b", "u1", 7)
    _add(db, "a", "u1", 999, month=MONTH - timedelta(days=1))

    with patch(LOOKUP, return_value=SizeFactors(compute_coefficient=1, concurrency_weight=1)):
        assert usage_per_member(db, NOW) == {("a", "u1"): 150, ("a", "u2"): 10, ("b", "u1"): 7}


def test_project_filter_keeps_one_project(db):
    _add(db, "a", "u1", 100)
    _add(db, "b", "u1", 7)

    assert usage_per_member(db, NOW, project="b") == {("b", "u1"): 7}


def test_each_size_row_is_multiplied_by_its_own_coefficient(db):
    _add(db, "a", "u1", 100)
    _add(db, "a", "u1", 50, size="large")
    factors = {"standard": SizeFactors(1, 1), "large": SizeFactors(3, 2)}

    with patch(LOOKUP, side_effect=factors.__getitem__):
        assert usage_per_member(db, NOW) == {("a", "u1"): 100 + 150}


def test_a_naive_now_is_read_as_utc(db):
    _add(db, "a", "u1", 100)

    assert usage_per_member(db, NOW.replace(tzinfo=None)) == {("a", "u1"): 100}
