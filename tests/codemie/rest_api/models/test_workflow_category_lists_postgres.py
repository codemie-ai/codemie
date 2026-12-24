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

"""The workflow lists behind a category's counts hold the same workflows as ``count_category_usage`` (EPMCDME-18546).

For a platform admin, ``WorkflowConfigIndexService.run`` with the ``categories`` filter (marketplace scope, and the
default scope that lists the non-global workflows) must give the numbers the category page shows as
``marketplace_workflow_count`` and ``project_workflow_count``. One known gap is pinned here, not closed: a legacy
autonomous workflow carrying the category is counted but never listed (AC5).

Gated on TEST_LOCAL_PG_URL (pytest.ini pins PG_URL to a dead port). Each test works in its own schema.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest
from pydantic.json import pydantic_encoder
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel

from codemie.clients import postgres
from codemie.core.models import UserEntity
from codemie.core.workflow_models.workflow_config import WorkflowConfig
from codemie.core.workflow_models.workflow_models import WorkflowMode
from codemie.repository import category_usage
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.hosted_application import (
    HostedApplicationJobs,
    HostedApplications,
    HostedApplicationStorageAttempts,
    HostedApplicationVersions,
)
from codemie.rest_api.models.mcp_config import MCPConfig
from codemie.rest_api.models.mcp_server_rows import SkillMcpServer, WorkflowMcpServer
from codemie.rest_api.models.skill import Skill, SkillVisibility
from codemie.rest_api.models.user_management import UserDB
from codemie.rest_api.security.user import User
from codemie.service.workflow_config.workflow_config_index_service import WorkflowConfigIndexService, WorkflowScope

_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = pytest.mark.skipif(not _URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against")

CATEGORY = "cat-1"
OTHER_CATEGORY = "cat-2"


def _engine_url() -> str:
    return _URL.replace("postgresql://", "postgresql+psycopg2://", 1)


@pytest.fixture
def engine(monkeypatch):
    schema = f"wfcat18546_{uuid.uuid4().hex[:12]}"
    admin = create_engine(_engine_url())
    try:
        with admin.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    except IntegrityError:  # another xdist worker created it first
        pass
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(
        _engine_url(),
        connect_args={"options": f"-csearch_path={schema},public"},
        json_serializer=lambda v: json.dumps(v, default=pydantic_encoder),  # as PostgresClient does
    )
    try:
        # ``Assistant``, ``HostedApplications`` and ``Skill`` only so the public ``count_category_usage`` can run its
        # four queries; the workflow lists under test read ``workflows`` alone.
        SQLModel.metadata.create_all(
            engine,
            tables=[
                UserDB.__table__,
                MCPConfig.__table__,
                WorkflowConfig.__table__,
                WorkflowMcpServer.__table__,
                Assistant.__table__,
                HostedApplications.__table__,
                HostedApplicationVersions.__table__,
                HostedApplicationJobs.__table__,
                HostedApplicationStorageAttempts.__table__,
                Skill.__table__,
                SkillMcpServer.__table__,
            ],
        )
        monkeypatch.setattr(postgres.PostgresClient, "get_engine", classmethod(lambda cls: engine))
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture
def admin_user():
    # ENV=local (pytest.ini) makes every ``User`` an admin; pinned here so the test does not depend on it.
    user = User(id="admin", username="admin", name="Admin", project_names=["demo"])
    user.is_admin = True
    return user


def add_workflow(
    engine,
    name: str,
    *,
    is_global: bool = False,
    categories: list[str] | None = None,
    mode: WorkflowMode = WorkflowMode.SEQUENTIAL,
) -> str:
    workflow = WorkflowConfig(
        name=name,
        description="d",
        project="demo",
        created_by=UserEntity(user_id="creator", username="creator", name="Creator"),
        yaml_config="",
        is_global=is_global,
        categories=[CATEGORY] if categories is None else categories,
        mode=mode,
    )
    workflow.save(refresh=True)  # fills the id and dates, as the application does
    return workflow.id


def seed(engine, *, marketplace: int, project: int) -> None:
    """``marketplace`` published and ``project`` unpublished sequential workflows in the category, plus noise."""
    for index in range(marketplace):
        add_workflow(engine, f"Published {index}", is_global=True)
    for index in range(project):
        add_workflow(engine, f"Private {index}")
    add_workflow(engine, "Uncategorised", categories=[])
    add_workflow(engine, "Uncategorised published", is_global=True, categories=[])
    add_workflow(engine, "Elsewhere", categories=[OTHER_CATEGORY])


def usage(engine):
    with Session(engine) as session:
        return category_usage.count_category_usage(session, [CATEGORY])[CATEGORY]


def listed(admin_user, scope: WorkflowScope | None):
    return WorkflowConfigIndexService.run(
        admin_user, False, 0, 100, filters={"categories": [CATEGORY]}, scope=scope, minimal_response=True
    )


def test_marketplace_and_project_lists_equal_counts(engine, admin_user):
    seed(engine, marketplace=2, project=3)
    counts = usage(engine)
    assert (counts.marketplace_workflows, counts.project_workflows) == (2, 3)

    marketplace = listed(admin_user, WorkflowScope.MARKETPLACE)
    assert marketplace.pagination.total == len(marketplace.data) == counts.marketplace_workflows
    assert {entry.name for entry in marketplace.data} == {"Published 0", "Published 1"}

    project = listed(admin_user, None)
    assert project.pagination.total == len(project.data) == counts.project_workflows
    assert {entry.name for entry in project.data} == {"Private 0", "Private 1", "Private 2"}


def test_legacy_autonomous_workflow_is_counted_not_listed(engine, admin_user):
    """AC5: a legacy autonomous workflow with the category is in the usage count and in no list.

    The lists exclude every non-sequential workflow (``ExcludeAutonomousWorkflowsModifier``) while the count does
    not look at ``mode``, so the category page can show a number its list cannot reach. This test pins that gap; it
    does not close it. Closing it (list them when the categories filter is set, count only sequential ones while the
    delete guard keeps the unfiltered count, or migrate the legacy rows) is a reported follow-up, not done here.
    """
    seed(engine, marketplace=2, project=3)
    before = usage(engine)
    marketplace_before, project_before = listed(admin_user, WorkflowScope.MARKETPLACE), listed(admin_user, None)

    add_workflow(engine, "Legacy autonomous published", is_global=True, mode=WorkflowMode.AUTONOMOUS)
    add_workflow(engine, "Legacy autonomous private", mode=WorkflowMode.AUTONOMOUS)

    after = usage(engine)
    assert after.marketplace_workflows == before.marketplace_workflows + 1
    assert after.project_workflows == before.project_workflows + 1
    marketplace, project = listed(admin_user, WorkflowScope.MARKETPLACE), listed(admin_user, None)
    assert marketplace.pagination.total == marketplace_before.pagination.total == before.marketplace_workflows
    assert project.pagination.total == project_before.pagination.total == before.project_workflows
    assert [entry.id for entry in marketplace.data] == [entry.id for entry in marketplace_before.data]
    assert [entry.id for entry in project.data] == [entry.id for entry in project_before.data]


def test_is_global_is_not_null_on_workflows(engine):
    """AC6: the usage count reads ``is_global IS TRUE`` and the list reads ``is_global = false``; neither sees NULL."""
    workflow_id = add_workflow(engine, "Never null")
    with pytest.raises(IntegrityError):
        with engine.begin() as conn:
            conn.execute(text("UPDATE workflows SET is_global = NULL WHERE id = :id"), {"id": workflow_id})


def add_skill(engine, name: str, *, visibility: SkillVisibility = SkillVisibility.PUBLIC, categories=None) -> str:
    """A skill with ``categories`` written as given, so odd stored shapes (JSON null, scalar) can be seeded too."""
    skill = Skill(
        id=str(uuid.uuid4()),
        name=name,
        description="d",
        content="c",
        project="demo",
        visibility=visibility,
        categories=[],
    )
    with Session(engine) as session:
        session.add(skill)
        session.commit()
        skill_id = skill.id
        session.execute(
            text("UPDATE skills SET categories = CAST(:value AS jsonb) WHERE id = :id"),
            {"value": json.dumps(categories), "id": skill_id},
        )
        session.commit()
    return skill_id


def test_skills_count_as_marketplace_when_public_and_project_otherwise(engine):
    add_skill(engine, "Public", visibility=SkillVisibility.PUBLIC, categories=[CATEGORY])
    add_skill(engine, "Project", visibility=SkillVisibility.PROJECT, categories=[CATEGORY])
    add_skill(engine, "Private", visibility=SkillVisibility.PRIVATE, categories=[CATEGORY, OTHER_CATEGORY])
    add_skill(engine, "Elsewhere", categories=[OTHER_CATEGORY])

    counts = usage(engine)

    assert (counts.marketplace_skills, counts.project_skills) == (1, 2)
    assert counts.total == 3


def test_a_skill_listing_a_category_twice_counts_once(engine):
    add_skill(engine, "Twice", categories=[CATEGORY, CATEGORY])

    counts = usage(engine)

    assert (counts.marketplace_skills, counts.project_skills) == (1, 0)


def test_sql_null_json_null_and_scalar_skill_categories_do_not_raise_and_count_nothing(engine):
    add_skill(engine, "Json null", categories=None)
    add_skill(engine, "Scalar string", categories=CATEGORY)
    add_skill(engine, "Scalar number", categories=7)
    add_skill(engine, "Object", categories={CATEGORY: 1})
    add_skill(engine, "Empty", categories=[])
    sql_null = add_skill(engine, "Sql null", categories=[])
    with engine.begin() as conn:
        conn.execute(text("UPDATE skills SET categories = NULL WHERE id = :id"), {"id": sql_null})

    counts = usage(engine)

    assert (counts.marketplace_skills, counts.project_skills) == (0, 0)
    with Session(engine) as session:
        assert category_usage.category_usage_names(session, CATEGORY, ["skills"], 10) == {"skills": []}


def test_skill_names_use_the_same_rule_as_the_counts(engine):
    add_skill(engine, "Beta", visibility=SkillVisibility.PRIVATE, categories=[CATEGORY])
    add_skill(engine, "Alpha", categories=[CATEGORY, CATEGORY])
    add_skill(engine, "Scalar", categories=CATEGORY)

    with Session(engine) as session:
        names = category_usage.category_usage_names(session, CATEGORY, ["skills"], 10)

    assert names == {"skills": ["Alpha", "Beta"]}
