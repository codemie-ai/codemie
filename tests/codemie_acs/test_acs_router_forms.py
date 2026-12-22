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

from collections.abc import Callable
from typing import NoReturn

from fastapi import APIRouter, Depends

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import Assistant
from codemie_acs.rest_api.security import Authorized, Gate, Visible
from tests.codemie_acs.router_routes import acs_area_routers, formless_routes

CAPABILITY_READ = ("GET", "/v1/acs/capabilities")
EXEMPT = (CAPABILITY_READ,)


def _not_found(_id: str) -> NoReturn:
    raise ExtendedHTTPException(code=404, message="not found")


def _denied() -> NoReturn:
    raise ExtendedHTTPException(code=401, message="denied")


def _handler_with(form: Callable[..., object]):
    def handler(_decision=Depends(form)):
        return None

    return handler


def _formless() -> None:
    return None


def test_the_capability_read_is_reported_without_its_exemption():
    assert formless_routes(acs_area_routers()) == ["GET /v1/acs/capabilities"]


def test_a_route_without_a_form_is_reported_by_method_and_path():
    router = APIRouter()
    router.add_api_route("/v1/acs/things", _formless, methods=["GET", "POST"])

    assert formless_routes([(router, "")]) == ["GET /v1/acs/things", "POST /v1/acs/things"]


def test_the_prefix_is_part_of_the_reported_path():
    router = APIRouter()
    router.add_api_route("/things", _formless, methods=["GET"])

    assert formless_routes([(router, "/v1/acs")]) == ["GET /v1/acs/things"]


def test_a_route_holding_a_visible_gate_or_authorized_form_passes():
    router = APIRouter()
    router.add_api_route("/list", _handler_with(Visible(Assistant, "assistant.list")), methods=["GET"])
    router.add_api_route("/gate", _handler_with(Gate("public:read")), methods=["GET"])
    router.add_api_route(
        "/things/{assistant_id}",
        _handler_with(Authorized(Assistant, "assistant.read", _not_found, _denied)),
        methods=["GET"],
    )

    assert formless_routes([(router, "")]) == []


def test_a_form_held_by_the_router_dependencies_covers_its_routes():
    router = APIRouter(dependencies=[Depends(Visible(Assistant, "assistant.list"))])
    router.add_api_route("/list", _formless, methods=["GET"])

    assert formless_routes([(router, "")]) == []


def test_a_form_held_by_a_nested_dependency_covers_the_route():
    def outer(_decision=Depends(Gate("public:read"))):
        return None

    router = APIRouter()
    router.add_api_route("/nested", _handler_with(outer), methods=["GET"])

    assert formless_routes([(router, "")]) == []


def test_the_exemption_does_not_cover_another_path_or_method():
    router = APIRouter()
    router.add_api_route("/v1/acs/other", _formless, methods=["GET"])
    router.add_api_route("/v1/acs/capabilities", _formless, methods=["POST"])
    router.add_api_route("/capabilities", _formless, methods=["GET"])

    assert formless_routes([(router, "")], EXEMPT) == [
        "GET /v1/acs/other",
        "POST /v1/acs/capabilities",
        "GET /capabilities",
    ]
