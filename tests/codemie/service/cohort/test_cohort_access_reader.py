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

import pytest
from sqlalchemy import Column, MetaData, String, Table, create_engine, event, insert
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from codemie.rest_api.models.cohort import (
    KIND_CUSTOM,
    KIND_PREDEFINED,
    Cohort,
    CohortMember,
    CohortModelAssignment,
    CohortStatus,
)
from codemie.rest_api.models.user_management import UserEnrichment
from codemie.service.cohort import cohort_access_reader
from codemie.service.cohort.cohort_access_reader import cohort_list_for_user


@pytest.fixture
def engine(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _attach(dbapi_connection, _record):
        dbapi_connection.execute("ATTACH DATABASE ':memory:' AS codemie")

    metadata = MetaData()
    Table(
        "users",
        metadata,
        Column("id", String, primary_key=True),
        Column("username", String),
        Column("email", String, unique=True),
        schema="codemie",
    )
    UserEnrichment.__table__.to_metadata(metadata)
    for model in (Cohort, CohortMember, CohortModelAssignment):
        model.__table__.to_metadata(metadata)
    metadata.create_all(engine)
    # UserDB is unqualified (resolved through the search path in PostgreSQL), so mirror it in the main schema.
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT, email TEXT)")
    monkeypatch.setattr(cohort_access_reader.PostgresClient, "get_engine", staticmethod(lambda: engine))
    return engine


def _users(engine, *rows):
    users = Table("users", MetaData(), Column("id", String), Column("username", String), Column("email", String))
    with Session(engine) as s:
        s.execute(insert(users), [{"id": i, "username": u, "email": e} for i, u, e in rows])
        s.commit()


def _custom(engine, cid, name, emails, models=None, default=None):
    with Session(engine) as s:
        s.add(Cohort(id=cid, name=name, status=CohortStatus.READY.value))
        s.flush()
        for e in emails:
            s.add(CohortMember(cohort_id=cid, email=e))
        if models is not None:
            s.add(CohortModelAssignment(kind=KIND_CUSTOM, key_a=cid, key_b=None, models=models, default_model=default))
        s.commit()


def _predefined(engine, user_id, email, country, models):
    with Session(engine) as s:
        s.execute(insert(UserEnrichment.__table__), [{"email": email, "user_id": user_id, "country": country}])
        s.add(CohortModelAssignment(kind=KIND_PREDEFINED, key_a="country", key_b=country, models=models))
        s.commit()


def test_two_limited_cohorts_give_the_intersection(engine):
    _users(engine, ("u1", "u1", "a@x.com"))
    _custom(engine, "c1", "One", ["a@x.com"], ["m1", "m2"])
    _custom(engine, "c2", "Two", ["a@x.com"], ["m2", "m3"])

    assert cohort_list_for_user("u1").models == frozenset({"m2"})


def test_cohort_defaults_come_in_cohort_name_order(engine):
    _users(engine, ("u1", "u1", "a@x.com"))
    _custom(engine, "c1", "beta", ["a@x.com"], ["m1", "m2"], default="m2")
    _custom(engine, "c2", "Alpha", ["a@x.com"], ["m1", "m2", "m3"], default="m1")
    _custom(engine, "c3", "Gamma", ["a@x.com"], ["m1", "m2"])
    _custom(engine, "c4", "Delta", ["a@x.com"])

    limit = cohort_list_for_user("u1")

    assert limit.models == frozenset({"m1", "m2"})
    assert limit.defaults == ("m1", "m2")


def test_unassigned_cohort_is_ignored(engine):
    _users(engine, ("u1", "u1", "a@x.com"))
    _custom(engine, "c1", "One", ["a@x.com"], ["m1"])
    _custom(engine, "c2", "Two", ["a@x.com"])

    assert cohort_list_for_user("u1").models == frozenset({"m1"})


def test_no_limited_cohort_returns_none(engine):
    _users(engine, ("u1", "u1", "a@x.com"))
    _custom(engine, "c1", "One", ["a@x.com"])
    _custom(engine, "c9", "Other", ["z@x.com"], ["m1"])

    assert cohort_list_for_user("u1") is None


def test_no_assignment_rows_runs_one_existence_query_only(engine):
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cur, stmt, *a: statements.append(stmt))

    assert cohort_list_for_user("u1") is None
    assert len(statements) == 1
    assert "cohort_model_assignment" in statements[0]


def test_custom_membership_found_by_user_email_when_username_differs_and_no_enrichment(engine):
    _users(engine, ("u1", "login-name", "Mixed.Case@x.com"))
    _custom(engine, "c1", "One", ["mixed.case@x.com"], ["m1"])

    assert cohort_list_for_user("u1").models == frozenset({"m1"})


def test_predefined_found_by_enrichment_user_id(engine):
    _users(engine, ("u1", "u1", "a@x.com"))
    _predefined(engine, "u1", "a@x.com", "PL", ["m5"])

    assert cohort_list_for_user("u1").models == frozenset({"m5"})


def test_database_error_is_raised(engine, monkeypatch):
    def boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(cohort_access_reader.PostgresClient, "get_engine", staticmethod(boom))

    with pytest.raises(RuntimeError):
        cohort_list_for_user("u1")
