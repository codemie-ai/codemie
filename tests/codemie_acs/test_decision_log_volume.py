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

import sys
from collections.abc import Callable
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy import text
from sqlalchemy.engine import Engine

from codemie.rest_api.main import app
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service.decision_log_pipeline import pipeline
from codemie_acs.service.decision_log_writer import DecisionLogWriter
from tests.codemie_acs.acs_rows import write_acs_rows, write_admin_assignments, write_member_assignments
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.login import as_user, load_user
from tests.codemie_acs.seed import ALPHA, OWNER, Seeded

pytestmark = pytest.mark.usefixtures("shipped_registry")

ASSISTANT_LIST = ("GET", "/v1/assistants")
ASSISTANT_DETAIL = ("GET", "/v1/assistants/id/{assistant_id}")
OWNED_ASSISTANT = "P"
EVENT_BYTES = text("SELECT event_id, event_type, pg_column_size(t.*) AS stored_bytes FROM acs_decision_event t")


@dataclass(frozen=True)
class RouteCall:
    event_type: str
    request: Callable[[TestClient, Seeded], Response]


def _list_assistants(client: TestClient, seeded: Seeded) -> Response:
    return client.get("/v1/assistants", params={"per_page": 12})


def _read_assistant(client: TestClient, seeded: Seeded) -> Response:
    return client.get(f"/v1/assistants/id/{seeded.assistant_id(OWNED_ASSISTANT)}")


MEASURED_ROUTES: dict[tuple[str, str], RouteCall] = {
    ASSISTANT_LIST: RouteCall("list.filtered", _list_assistants),
    ASSISTANT_DETAIL: RouteCall("decision.made", _read_assistant),
}


def _stored_events(engine: Engine) -> dict[str, tuple[str, int]]:
    with engine.connect() as connection:
        return {row.event_id: (row.event_type, row.stored_bytes) for row in connection.execute(EVENT_BYTES)}


def _report_line(route: tuple[str, str], events: dict[str, tuple[str, int]]) -> str:
    method, path = route
    types = ",".join(sorted({event_type for event_type, _ in events.values()}))
    sizes = ",".join(str(stored_bytes) for _, stored_bytes in events.values())
    return (
        f"acs_decision_log_volume: route={method} {path}, events={len(events)}, types={types}, bytes_per_event={sizes}"
    )


@pytest.fixture
def writer(partitioned: Engine) -> DecisionLogWriter:
    return DecisionLogWriter(pipeline.queue, partitioned)


def test_each_measured_route_stores_one_event_and_reports_the_bytes_of_each_stored_event(
    sync_engine: Engine, seeded: Seeded, writer: DecisionLogWriter, capsys: pytest.CaptureFixture[str]
) -> None:
    lifetimes = write_acs_rows(sync_engine, seeded)
    write_admin_assignments(sync_engine, seeded, lifetimes[ALPHA])
    write_member_assignments(sync_engine, seeded)
    set_mode(sync_engine, AcsMode.ENFORCE)
    client = TestClient(app)
    recorded: dict[tuple[str, str], dict[str, tuple[str, int]]] = {}
    known: set[str] = set()

    for route, call in MEASURED_ROUTES.items():
        with as_user(load_user(seeded.users[OWNER])):
            response = call.request(client, seeded)
        assert response.status_code == 200, (route, response.text)
        assert writer.run_pass()
        stored = _stored_events(sync_engine)
        recorded[route] = {event_id: row for event_id, row in stored.items() if event_id not in known}
        known.update(stored)

    with capsys.disabled():
        for route, events in recorded.items():
            sys.stdout.write(f"{_report_line(route, events)}\n")
    for route, call in MEASURED_ROUTES.items():
        assert [event_type for event_type, _ in recorded[route].values()] == [call.event_type], route
        assert all(stored_bytes > 0 for _, stored_bytes in recorded[route].values()), route
