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

from typing import NoReturn

import pytest
from fastapi import APIRouter, Depends, FastAPI

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import Application
from codemie.rest_api.main import app as main_app
from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.skill import Skill
from codemie.rest_api.routers.assistant.catalog import assistant_read_access
from codemie_acs.rest_api.security import Authorized
from codemie_acs.service.decision import ObjectDecision
from codemie_acs.service.registry.route_links import ROUTE_LINKS
from tests.codemie_acs.router_routes import form_problems, route_forms, unscanned_forms

SHIPPED_LINKS = {(link.method, link.path): link.operations for link in ROUTE_LINKS}
ASSISTANT_PATH = "/test-assistants/{assistant_id}"
SKILL_DELETE_PATH = "/v1/skills/{skill_id}"


def _not_found(_id: str) -> NoReturn:
    raise ExtendedHTTPException(code=404, message="not found")


def _denied() -> NoReturn:
    raise ExtendedHTTPException(code=401, message="denied")


def _form(model, operation, **options) -> Authorized:
    return Authorized(model, operation, _not_found, _denied, **options)


def _router_with(form: Authorized, path: str, method: str = "GET") -> APIRouter:
    router = APIRouter()

    def handler(decision: ObjectDecision = Depends(form)):
        return decision

    router.add_api_route(path, handler, methods=[method])
    return router


def _problems(router: APIRouter, links=None) -> list[str]:
    return [
        problem
        for method, path, form in route_forms([(router, "")])
        for problem in form_problems(method, path, form, links or {})
    ]


def test_a_form_with_an_owned_record_operation_fails_as_not_an_object_operation():
    router = _router_with(_form(Assistant, "mapping.manage"), ASSISTANT_PATH)

    assert _problems(router) == [
        f"GET {ASSISTANT_PATH}: mapping.manage is not an object operation of the type assistant"
    ]


def test_a_form_on_an_unregistered_model_fails_naming_the_route_and_that_it_has_no_registration():
    router = _router_with(_form(Application, "application.read"), "/test-apps/{application_id}")

    problems = _problems(router)

    assert len(problems) == 1
    assert problems[0].startswith("GET /test-apps/{application_id}")
    assert "no registration" in problems[0]


def test_an_operation_of_another_type_fails_as_not_an_object_operation_of_the_type():
    router = _router_with(_form(Assistant, "skill.read"), ASSISTANT_PATH)

    problems = _problems(router)

    assert len(problems) == 1
    assert problems[0].startswith(f"GET {ASSISTANT_PATH}")
    assert "not an object operation of the type" in problems[0]


def test_a_path_without_the_id_parameter_fails_naming_the_missing_parameter():
    router = _router_with(_form(Assistant, "assistant.read"), "/test-assistants/{other_id}")

    problems = _problems(router)

    assert len(problems) == 1
    assert problems[0].startswith("GET /test-assistants/{other_id}")
    assert "missing path parameter" in problems[0]
    assert "assistant_id" in problems[0]


def test_an_id_parameter_named_on_the_form_but_absent_from_the_path_fails():
    router = _router_with(_form(Skill, "skill.read", id_param="sid"), "/test-skills/{skill_id}")

    problems = _problems(router)

    assert len(problems) == 1
    assert "missing path parameter" in problems[0]
    assert "sid" in problems[0]


def test_an_id_parameter_named_on_the_form_and_present_in_the_path_passes():
    router = _router_with(_form(Skill, "skill.read", id_param="sid"), "/test-skills/{sid}")

    assert _problems(router) == []


def test_an_operation_that_is_not_among_the_links_of_a_linked_route_fails():
    router = _router_with(_form(Skill, "skill.read"), SKILL_DELETE_PATH, "DELETE")

    problems = _problems(router, SHIPPED_LINKS)

    assert len(problems) == 1
    assert problems[0].startswith(f"DELETE {SKILL_DELETE_PATH}")
    assert "operation not among the route's links" in problems[0]


def test_a_linked_route_passes_when_the_form_names_any_one_of_its_operations():
    router = _router_with(_form(Skill, "skill.delete"), SKILL_DELETE_PATH, "DELETE")

    assert _problems(router, SHIPPED_LINKS) == []


def test_a_form_in_a_router_level_dependency_is_found_and_checked():
    form = _form(Assistant, "skill.read")
    router = APIRouter(dependencies=[Depends(form)])

    @router.get(ASSISTANT_PATH)
    def read():
        return None

    assert route_forms([(router, "")]) == [("GET", ASSISTANT_PATH, form)]
    assert len(_problems(router)) == 1


def test_a_form_nested_in_another_dependency_is_found():
    form = _form(Assistant, "assistant.read")

    def outer(_decision: ObjectDecision = Depends(form)):
        return None

    router = APIRouter()

    @router.get(ASSISTANT_PATH)
    def read(_outer: None = Depends(outer)):
        return None

    assert [found for _, _, found in route_forms([(router, "")])] == [form]


def test_a_router_prefix_is_part_of_the_checked_path():
    router = _router_with(_form(Assistant, "assistant.read"), "/{assistant_id}")

    forms = route_forms([(router, "/test-prefix")])

    assert [(method, path) for method, path, _ in forms] == [("GET", "/test-prefix/{assistant_id}")]


@pytest.fixture(scope="module")
def app_forms() -> list[tuple[str, str, Authorized]]:
    return route_forms()


def test_the_app_routers_carry_the_assistant_detail_form(app_forms):
    assert any(form is assistant_read_access for _, _, form in app_forms)


def test_every_form_in_the_app_routers_holds():
    problems = [
        problem for method, path, form in route_forms() for problem in form_problems(method, path, form, SHIPPED_LINKS)
    ]

    if problems:
        raise AssertionError("route forms that do not hold: " + "; ".join(problems))


def test_a_form_mounted_in_the_app_and_missed_by_the_scan_is_reported():
    app = FastAPI()
    app.include_router(_router_with(_form(Assistant, "assistant.read"), "/{assistant_id}"), prefix="/test-mounted")

    assert unscanned_forms(app, scanned=[]) == ["GET /test-mounted/{assistant_id}"]


def test_every_form_mounted_in_the_app_is_found_by_the_router_scan(app_forms):
    missed = unscanned_forms(main_app, scanned=app_forms)

    if missed:
        raise AssertionError("forms mounted in the app that the router scan does not reach: " + "; ".join(missed))
