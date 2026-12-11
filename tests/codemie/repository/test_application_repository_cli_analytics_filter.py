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

"""DB-backed tests of the tri-state cli_analytics_enabled project-list filter (EPMCDME-18060)."""

from datetime import datetime
from unittest.mock import patch
from uuid import UUID

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session

from codemie.configs import config
from codemie.core.models import Application
from codemie.repository.application_repository import (
    CliAnalyticsFilter,
    ProjectListFilters,
    ProjectListPage,
    application_repository,
)
from codemie.rest_api.models.user_management import UserProject
from codemie.rest_api.security.user import User
from codemie.service.budget.budget_models import ProjectBudgetAssignment
from codemie.service.project import cli_analytics_policy as policy
from tests.codemie.service.project import registration_db

CC = UUID("11111111-1111-4111-8111-111111111111")


def make_user(user_id: str, **kwargs) -> User:
    with patch.object(config, "ENV", "dev"):
        return User(id=user_id, email=f"{user_id}@example.com", **kwargs)


# The project admin of A has a membership row (is_project_admin) but A is not in the User's project_names:
# admin rights come from admin_project_names, the visibility from the membership row.
USERS = {
    "admin": lambda: make_user("u-admin", is_admin=True),
    "maintainer": lambda: make_user("u-maint", is_maintainer=True),
    "project_admin": lambda: make_user("u-padmin", admin_project_names=["A"]),
    "auditor": lambda: make_user("u-aud", is_auditor=True),
    "member": lambda: make_user("u-member", project_names=["A", "C"]),
}


@pytest.fixture
def session():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    saved = registration_db.create(engine)
    try:
        with Session(engine) as s:
            registration_db.add_project(s, "A", cli_analytics_enabled=True)
            registration_db.add_project(s, "B", cli_analytics_enabled=True)
            registration_db.add_project(s, "C", cli_analytics_enabled=False)
            registration_db.add_project(s, "P", project_type="personal", created_by="u-admin")
            registration_db.add_project(s, "gone", cli_analytics_enabled=True, deleted=True)
            now = datetime.now()
            for uid, name, admin in [
                ("u-padmin", "A", True),
                ("u-member", "A", False),
                ("u-member", "C", False),
                ("u-aud", "A", False),
            ]:
                s.add(
                    UserProject(
                        user_id=uid,
                        project_name=name,
                        is_project_admin=admin,
                        date=now,
                        update_date=now,
                    )
                )
            s.commit()
            yield s
    finally:
        registration_db.restore(saved)


def listed(session, label, enabled, per_page=2, **filters) -> tuple[set[str], int]:
    """Walk every page the way the router calls the repository; return (names, reported total)."""
    user = USERS[label]()
    names, page, total = [], 0, 0
    while True:
        projects, total = application_repository.list_visible_projects_paginated(
            session=session,
            user_id=user.id,
            is_admin=user.is_admin or user.is_auditor,
            filters=ProjectListFilters(cli_analytics=policy.list_filter(user, enabled), **filters),
            paging=ProjectListPage(page=page, per_page=per_page),
        )
        names += [p.name for p in projects]
        if len(projects) < per_page:
            break
        page += 1
    assert len(names) == len(set(names))
    assert total == len(names)
    return set(names), total


# label -> (names for True, names for False)
EXPECTED = {
    "admin": ({"A", "B"}, {"C", "P"}),
    "maintainer": ({"A", "B"}, {"C", "P"}),
    "project_admin": ({"A"}, set()),
    "auditor": (set(), set()),
    "member": (set(), set()),
}


@pytest.mark.parametrize("label", EXPECTED)
def test_role_matrix(session, label):
    on, off = EXPECTED[label]

    assert listed(session, label, True)[0] == on
    assert listed(session, label, False)[0] == off


@pytest.mark.parametrize("label", EXPECTED)
def test_true_and_false_are_disjoint_and_union_is_the_in_scope_unfiltered_set(session, label):
    on, _ = listed(session, label, True)
    off, _ = listed(session, label, False)
    unfiltered, _ = listed(session, label, None)
    scope = policy.view_scope(USERS[label]())

    assert on.isdisjoint(off)
    assert on | off == {n for n in unfiltered if scope.allows(n)}


def test_project_admin_matches_the_project_through_the_membership_row(session):
    assert listed(session, "project_admin", True) == ({"A"}, 1)
    assert listed(session, "project_admin", None)[0] == {"A"}


def test_auditor_gets_empty_total_zero_but_unfiltered_still_sees_everything(session):
    assert listed(session, "auditor", True) == (set(), 0)
    assert listed(session, "auditor", False) == (set(), 0)
    assert listed(session, "auditor", None)[0] == {"A", "B", "C", "P"}


@pytest.mark.parametrize("enabled", [True, False])
def test_filter_with_empty_scope_returns_nothing(session, enabled):
    empty = CliAnalyticsFilter(enabled=enabled, global_view=False, project_names=frozenset())

    projects, total = application_repository.list_visible_projects_paginated(
        session=session,
        user_id="u-admin",
        is_admin=True,
        filters=ProjectListFilters(cli_analytics=empty),
    )

    assert (projects, total) == ([], 0)


def test_personal_project_matches_false_only_and_only_for_global_scope(session):
    assert "P" in listed(session, "admin", False)[0]
    assert "P" not in listed(session, "admin", True)[0]
    assert "P" not in listed(session, "project_admin", False)[0]


def test_combines_with_search(session):
    assert listed(session, "admin", True, search="B")[0] == {"B"}
    assert listed(session, "admin", True, search="C")[0] == set()


def test_combines_with_cost_center(session):
    a = session.get(Application, "A")
    a.cost_center_id = CC
    session.add(a)
    session.commit()

    assert listed(session, "admin", True, cost_center_ids=[CC])[0] == {"A"}
    assert listed(session, "admin", False, cost_center_ids=[CC])[0] == set()


def test_combines_with_assigned_budget(session):
    session.add(
        ProjectBudgetAssignment(
            project_name="B", budget_category="platform", budget_id="b-1", assigned_by="x", allocation_mode="equal"
        )
    )
    session.commit()

    assert listed(session, "admin", True, has_assigned_budgets=True)[0] == {"B"}
    assert listed(session, "admin", False, has_assigned_budgets=True)[0] == set()


def test_flipping_the_setting_moves_the_project_between_results(session):
    assert "B" in listed(session, "admin", True)[0]

    b = session.get(Application, "B")
    b.cli_analytics_enabled = False
    session.add(b)
    session.commit()

    assert "B" not in listed(session, "admin", True)[0]
    assert "B" in listed(session, "admin", False)[0]


@pytest.mark.parametrize("label", EXPECTED)
def test_status_key_is_present_exactly_for_projects_in_a_filtered_result(session, label):
    user = USERS[label]()
    on, _ = listed(session, label, True)
    off, _ = listed(session, label, False)
    visible_names, _ = listed(session, label, None)

    with_key = {n for n in visible_names if policy.visible_value(user, n, True) is not None}

    assert with_key == on | off
