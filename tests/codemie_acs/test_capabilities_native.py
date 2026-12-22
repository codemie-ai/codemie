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

import pytest

from codemie.rest_api.security.user import User
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import Capabilities
from codemie_acs.service.registry.roles import PROJECT_ADMIN
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.vocabulary import OverrideEffect
from tests.codemie_acs.acs_rows import add_assignment, add_lifetime, add_override, add_project_name, add_subject
from tests.codemie_acs.capture import set_mode

SITE = "/v1/acs/capabilities"
SUBJECT = "reader"
READER = User(id=SUBJECT, username=SUBJECT, name="Reader")
ALPHA = "alpha"
PLATFORM_CODE = "data-source:import"
PROJECT_CODE = "project:update"


@pytest.fixture
def world(sync_engine):
    sync(SHIPPED_REGISTRY)
    set_mode(sync_engine, AcsMode.ENFORCE)
    add_subject(sync_engine, SUBJECT)
    add_override(sync_engine, SUBJECT, PLATFORM_CODE, OverrideEffect.GRANT)
    project_key = add_lifetime(sync_engine, [])
    add_project_name(sync_engine, project_key, ALPHA)
    add_assignment(sync_engine, SUBJECT, PROJECT_ADMIN, project_key)
    return sync_engine


def _read(project_name: str | None) -> Capabilities:
    return facade.capabilities(make_context(READER, "corr"), project_name, SITE)


def test_without_a_project_the_platform_permissions_come_with_every_scoped_project(world):
    result = _read(None)

    assert PLATFORM_CODE in result.permissions
    assert PROJECT_CODE not in result.permissions
    assert dict(result.scoped)[PROJECT_CODE] == (ALPHA,)


def test_a_known_project_adds_the_permissions_held_in_it(world):
    result = _read(ALPHA)

    assert PLATFORM_CODE in result.permissions
    assert PROJECT_CODE in result.permissions
    assert dict(result.scoped)[PROJECT_CODE] == (ALPHA,)


def test_an_unknown_project_gives_the_platform_permissions_only(world):
    assert _read("missing").permissions == _read(None).permissions
