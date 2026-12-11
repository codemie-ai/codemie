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

"""CodeMinions per-project enablement: the service and its repository (spec "Enablement", AC10-AC13, AC15)."""

from __future__ import annotations

import pytest
from sqlmodel import SQLModel

from codemie.core.exceptions import ExtendedHTTPException
from codemie.repository.codeminions_project_repository import CodeMinionsProjectRepository
from codemie.rest_api.models.codeminions import CodeMinionsProject
from codemie.service.codeminions import projects
from codemie.service.codeminions.projects import CodeMinionsProjects
from tests.codemie.sqlite_harness import constrained_sqlite_engine


@pytest.fixture
def repository():
    engine = constrained_sqlite_engine()
    SQLModel.metadata.create_all(engine, tables=[CodeMinionsProject.__table__])
    yield CodeMinionsProjectRepository(engine=engine)
    engine.dispose()


def _service(repository, known=("p1",)) -> CodeMinionsProjects:
    return CodeMinionsProjects(repository, project_exists=lambda name: name in known)


def test_project_without_row_is_not_enabled(repository):
    assert _service(repository).is_project_enabled("p1") is False


def test_only_an_enabled_row_enables(repository):
    service = _service(repository, known=("on", "off"))
    service.set_enabled("on", True, "admin-1")
    service.set_enabled("off", False, "admin-1")
    assert service.is_project_enabled("on") is True
    assert service.is_project_enabled("off") is False


def test_set_enabled_upserts_and_records_the_admin(repository):
    service = _service(repository)
    first = service.set_enabled("p1", True, "admin-1")
    second = service.set_enabled("p1", False, "admin-2")
    assert (first.enabled, first.updated_by) == (True, "admin-1")
    assert (second.enabled, second.updated_by) == (False, "admin-2")
    assert second.updated_at >= first.updated_at
    assert [row.project for row in service.list_all()] == ["p1"]


def test_set_enabled_for_unknown_or_deleted_project_is_404_and_writes_nothing(repository):
    service = _service(repository)
    with pytest.raises(ExtendedHTTPException) as error:
        service.set_enabled("ghost", True, "admin-1")
    assert error.value.code == 404
    assert service.list_all() == []


def test_default_lookup_uses_active_applications_only(monkeypatch, repository):
    seen = []

    def _active(_session, name):
        seen.append(name)
        return None

    monkeypatch.setattr(projects.application_repository, "get_active_by_name", _active)
    with pytest.raises(ExtendedHTTPException):
        CodeMinionsProjects(repository).set_enabled("ghost", True, "admin-1")
    assert seen == ["ghost"]


def test_module_is_project_enabled_reads_the_default_repository(monkeypatch, repository):
    monkeypatch.setattr(projects, "_default", _service(repository))
    projects._default.set_enabled("p1", True, "admin-1")
    assert projects.is_project_enabled("p1") is True
    assert projects.is_project_enabled("p2") is False
