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

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import update
from sqlalchemy.engine import Engine

from codemie_acs.models import acs_permission, acs_project
from codemie_acs.repository import relation
from codemie_acs.service.registry.roles import ADMIN, PROJECT_ADMIN
from codemie_acs.vocabulary import OverrideEffect, SubjectType
from tests.codemie_acs.acs_rows import add_assignment, add_lifetime, add_override, add_project_name, add_subject
from tests.codemie_acs.conftest import seed_shipped_registry

SUBJECT = "subject"
TIME = datetime(2026, 6, 1, 12, tzinfo=UTC)
ALPHA = "alpha"
BETA = "beta"

PROJECT_UPDATE = "project:update"
PLATFORM_ONLY = {"data-source:import", "conversation:admin-list"}


@pytest.fixture
def engine(sync_engine) -> Engine:
    seed_shipped_registry()
    add_subject(sync_engine, SUBJECT)
    return sync_engine


def _project(engine: Engine, name: str | None) -> int:
    project_key = add_lifetime(engine, [])
    if name is not None:
        add_project_name(engine, project_key, name)
    return project_key


def _scoped(engine: Engine) -> set[tuple[str, str]]:
    binds = {**relation.subject_binds(SUBJECT, SubjectType.USER), relation.TIME_PARAM: TIME}
    with engine.connect() as connection:
        rows = connection.execute(relation.scoped_permissions(), binds).all()
    assert len(rows) == len({row.permission_code for row in rows})
    return {(row.permission_code, name) for row in rows for name in row.project_names}


def _effective(engine: Engine) -> set[str]:
    binds = {
        **relation.subject_binds(SUBJECT, SubjectType.USER),
        relation.TIME_PARAM: TIME,
        relation.PROJECT_NAME_PARAM: None,
    }
    with engine.connect() as connection:
        return set(connection.execute(relation.effective_permissions(), binds).scalars())


def test_a_project_scoped_assignment_gives_the_permission_with_the_project_name(engine):
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, _project(engine, ALPHA))

    assert (PROJECT_UPDATE, ALPHA) in _scoped(engine)
    assert PROJECT_UPDATE not in _effective(engine)


def test_assignments_of_two_projects_name_both_projects(engine):
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, _project(engine, ALPHA))
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, _project(engine, BETA))

    assert {(code, name) for code, name in _scoped(engine) if code == PROJECT_UPDATE} == {
        (PROJECT_UPDATE, ALPHA),
        (PROJECT_UPDATE, BETA),
    }


def test_a_project_scoped_assignment_gives_no_permission_that_counts_only_at_platform_scope(engine):
    add_assignment(engine, SUBJECT, ADMIN, _project(engine, ALPHA))

    scoped_codes = {code for code, _ in _scoped(engine)}
    assert PROJECT_UPDATE in scoped_codes
    assert PLATFORM_ONLY.isdisjoint(scoped_codes)
    assert PLATFORM_ONLY.isdisjoint(_effective(engine))


def test_a_platform_assignment_of_the_same_code_takes_it_out_of_the_scoped_rows(engine):
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, _project(engine, ALPHA))
    add_assignment(engine, SUBJECT, ADMIN)

    assert PROJECT_UPDATE in _effective(engine)
    assert PROJECT_UPDATE not in {code for code, _ in _scoped(engine)}


def test_a_grant_override_of_the_same_code_takes_it_out_of_the_scoped_rows(engine):
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, _project(engine, ALPHA))
    add_override(engine, SUBJECT, PROJECT_UPDATE, OverrideEffect.GRANT)

    assert PROJECT_UPDATE in _effective(engine)
    assert PROJECT_UPDATE not in {code for code, _ in _scoped(engine)}


def test_a_deny_override_takes_the_code_out_of_the_scoped_rows(engine):
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, _project(engine, ALPHA))
    add_override(engine, SUBJECT, PROJECT_UPDATE, OverrideEffect.DENY)

    scoped_codes = {code for code, _ in _scoped(engine)}
    assert PROJECT_UPDATE not in scoped_codes
    assert "integration:create" in scoped_codes


def test_a_retired_permission_gives_no_scoped_row(engine):
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, _project(engine, ALPHA))
    with engine.begin() as connection:
        connection.execute(
            update(acs_permission).where(acs_permission.c.code == PROJECT_UPDATE).values(retired_at=TIME)
        )

    assert PROJECT_UPDATE not in {code for code, _ in _scoped(engine)}


def test_a_project_without_a_name_row_gives_no_scoped_row(engine):
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, _project(engine, None))

    assert _scoped(engine) == set()


def test_an_ended_project_gives_no_scoped_row(engine):
    ended = _project(engine, ALPHA)
    add_assignment(engine, SUBJECT, PROJECT_ADMIN, ended)
    with engine.begin() as connection:
        connection.execute(update(acs_project).where(acs_project.c.project_key == ended).values(ended_at=TIME))

    assert _scoped(engine) == set()
