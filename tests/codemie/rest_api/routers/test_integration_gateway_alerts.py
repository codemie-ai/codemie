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

"""Alerts router: AC9 rows written through the sink in one strict call, schema limits and the 503 paths."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from codemie.rest_api.routers import integration_gateway_alerts as alerts_module
from codemie.rest_api.routers.integration_gateway_alerts import make_alerts_router
from codemie.service.integration_audit.sink import ALERT_MAX_IN_FLIGHT, AuditWriteError
from codemie.service.integration_gateway.callers import CallerKinds
from codemie.service.integration_gateway.contract.loader import validator
from codemie.service.integration_gateway.decide import DECIDE_BUDGET_SECONDS
from codemie.service.integration_gateway.urls import url_for_audit

URL = "/v1/integration-gateway/alerts"
QUERY_VALUE = "findme"
NOW = datetime(2026, 11, 19, 10, 5, tzinfo=UTC)


class FakeSink:
    def __init__(self, error: Exception | None = None, gate: asyncio.Event | None = None):
        self.calls: list[tuple] = []
        self.error = error
        self.gate = gate

    async def record(self, records, *, strict, deadline):
        self.calls.append((list(records), strict, deadline))
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error


def _item(**over):
    item = {
        "time": "2026-11-19T10:00:00Z",
        "platform": "plat-1",
        "sandbox_provider": "prov-1",
        "sandbox_scope": "scope-1",
        "sandbox_name": "name-1",
        "kind": "git_denied",
        "destination": f"https://git.example.com/org/repo?token={QUERY_VALUE}&a=1",
        "request_id": "req-1",
    }
    item.update(over)
    return item


DEFAULT_KIND = "default-kind"
OTHER_KIND = "other-kind"


def _kinds(default: str | None = DEFAULT_KIND) -> CallerKinds:
    kinds = CallerKinds()
    if default is not None:
        kinds.register(default, object(), alerts_default=True)
    kinds.register(OTHER_KIND, object())
    return kinds


def _client(sink, kinds: CallerKinds | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(make_alerts_router(sink, kinds or _kinds(), clock=lambda: NOW))
    return TestClient(app)


def test_alerts_are_written_as_one_strict_batch_of_alert_rows():
    sink = FakeSink()
    before = time.monotonic()

    response = _client(sink).post(URL, json={"alerts": [_item(), _item(request_id="req-2")]})

    assert response.status_code == 202
    assert len(sink.calls) == 1
    records, strict, deadline = sink.calls[0]
    assert strict is True
    assert before + DECIDE_BUDGET_SECONDS - 0.5 <= deadline <= time.monotonic() + DECIDE_BUDGET_SECONDS
    assert len(records) == 2
    row = records[0]
    assert row.decision == "alert"
    assert row.source == "platform"
    assert row.caller.kind == DEFAULT_KIND
    assert (row.caller.iss, row.caller.sub, row.caller.principal) == (None, None, None)
    assert dict(row.caller.attributes) == {
        "platform": "plat-1",
        "sandbox_provider": "prov-1",
        "sandbox_scope": "scope-1",
        "sandbox_name": "name-1",
    }
    assert row.reason == "git_denied"
    assert row.url == url_for_audit(_item()["destination"], "", True)
    assert QUERY_VALUE not in row.url
    assert row.method is None and row.route is None and row.trace_id is None
    assert row.request_id == "req-1" and records[1].request_id == "req-2"
    assert row.time.startswith("2026-11-19T10:00:00")
    assert len({r.id for r in records}) == 2


def test_optional_attributes_are_left_out_when_not_sent():
    sink = FakeSink()
    item = _item()
    for key in ("sandbox_provider", "sandbox_scope", "sandbox_name", "request_id"):
        del item[key]

    assert _client(sink).post(URL, json={"alerts": [item]}).status_code == 202

    row = sink.calls[0][0][0]
    assert dict(row.caller.attributes) == {"platform": "plat-1"}
    assert row.request_id is None


def test_invalid_request_id_is_not_stored():
    sink = FakeSink()

    assert _client(sink).post(URL, json={"alerts": [_item(request_id="bad id!")]}).status_code == 202

    assert sink.calls[0][0][0].request_id is None


@pytest.mark.parametrize(
    "alerts",
    [
        [],
        [_item()] * 101,
        [{k: v for k, v in _item().items() if k != "kind"}],
        [{k: v for k, v in _item().items() if k != "destination"}],
        [{k: v for k, v in _item().items() if k != "platform"}],
        [{k: v for k, v in _item().items() if k != "time"}],
        [_item(kind="k" * 65)],
        [_item(platform="p" * 65)],
        [_item(sandbox_provider="a" * 254)],
        [_item(sandbox_scope="a" * 254)],
        [_item(sandbox_name="a" * 254)],
        [_item(destination="d" * 2049)],
        [_item(request_id="r" * 129)],
        [_item(time="not a time")],
        [_item(kind="git_denied\nforged line")],
        [_item(kind="git denied")],
    ],
)
def test_schema_violations_are_422_and_write_nothing(alerts):
    sink = FakeSink()

    assert _client(sink).post(URL, json={"alerts": alerts}).status_code == 422
    assert sink.calls == []


def test_exactly_one_hundred_items_are_accepted():
    sink = FakeSink()

    assert _client(sink).post(URL, json={"alerts": [_item()] * 100}).status_code == 202
    assert len(sink.calls[0][0]) == 100


def test_sink_failure_is_503_without_leaking_the_destination(monkeypatch):
    sink = FakeSink(error=AuditWriteError("OperationalError"))
    mock = MagicMock()
    monkeypatch.setattr(alerts_module, "logger", mock)

    response = _client(sink).post(URL, json={"alerts": [_item()]})
    logged = " ".join(str(c.args[0]) for c in mock.warning.call_args_list)

    assert response.status_code == 503
    assert QUERY_VALUE not in response.text
    assert QUERY_VALUE not in logged and "git.example.com" not in logged
    assert "kind=git_denied" in logged and "AuditWriteError" in logged


@pytest.mark.asyncio
async def test_taken_concurrency_bound_is_503():
    import httpx

    gate = asyncio.Event()
    sink = FakeSink(gate=gate)
    app = FastAPI()
    app.include_router(make_alerts_router(sink, _kinds()))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        held = [asyncio.create_task(client.post(URL, json={"alerts": [_item()]})) for _ in range(ALERT_MAX_IN_FLIGHT)]
        while len(sink.calls) < ALERT_MAX_IN_FLIGHT:
            await asyncio.sleep(0.01)

        refused = await client.post(URL, json={"alerts": [_item()]})
        gate.set()
        done = await asyncio.gather(*held)

    assert refused.status_code == 503
    assert [r.status_code for r in done] == [202] * ALERT_MAX_IN_FLIGHT


@pytest.mark.parametrize(
    ("destination", "expected"),
    [
        ("https://u:p@h/x?a=1&b", "https://h/x?a=***&***"),
        ("h/x?a=1", "h/x?a=***"),
        ("https://h/x?a=1#frag", "https://h/x?a=***"),
        ("http://[", "http://["),
        ("//user:pass@host/x?a=1", "//host/x?a=***"),
    ],
)
def test_destination_is_audited_in_the_shared_masked_form(destination, expected):
    sink = FakeSink()

    assert _client(sink).post(URL, json={"alerts": [_item(destination=destination)]}).status_code == 202

    assert sink.calls[0][0][0].url == expected


def test_destination_userinfo_and_fragment_are_not_stored():
    sink = FakeSink()
    destination = f"https://user:pass@git.example.com:8443/org/repo?token={QUERY_VALUE}#frag"

    assert _client(sink).post(URL, json={"alerts": [_item(destination=destination)]}).status_code == 202

    url = sink.calls[0][0][0].url
    assert url == "https://git.example.com:8443/org/repo?token=***"
    assert "user" not in url and "pass" not in url and "frag" not in url


@pytest.mark.parametrize("offset", [timedelta(days=366), timedelta(hours=-1)])
def test_an_alert_time_outside_the_retention_window_is_stored_at_server_time(monkeypatch, offset):
    from codemie.configs import config

    monkeypatch.setattr(config, "INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS", 365)
    sink = FakeSink()
    posted = (NOW - offset).isoformat()

    assert _client(sink).post(URL, json={"alerts": [_item(time=posted)]}).status_code == 202

    row = sink.calls[0][0][0]
    assert row.time == NOW.isoformat()
    assert row.caller.attributes["reported_time"] == posted


def test_an_alert_time_within_the_window_is_kept(monkeypatch):
    from codemie.configs import config

    monkeypatch.setattr(config, "INTEGRATION_GATEWAY_AUDIT_RETENTION_DAYS", 365)
    sink = FakeSink()
    posted = NOW - timedelta(days=30)

    assert _client(sink).post(URL, json={"alerts": [_item(time=posted.isoformat())]}).status_code == 202

    row = sink.calls[0][0][0]
    assert row.time == posted.isoformat()
    assert "reported_time" not in row.caller.attributes


# --- AR-8: the caller kind comes from the body or the registry, and the wire is in the versioned contract -----------


def test_a_registered_caller_kind_in_the_body_is_the_row_kind():
    sink = FakeSink()

    assert _client(sink).post(URL, json={"alerts": [_item(caller_kind=OTHER_KIND)]}).status_code == 202

    assert sink.calls[0][0][0].caller.kind == OTHER_KIND


def test_an_unregistered_caller_kind_is_recorded_as_sent_and_flagged(monkeypatch):
    """AR-17: version skew never loses the record of a platform refusal; the row says the kind is not registered."""
    sink = FakeSink()
    warnings: list[str] = []
    monkeypatch.setattr(alerts_module.logger, "warning", warnings.append)

    assert _client(sink).post(URL, json={"alerts": [_item(), _item(caller_kind="nope")]}).status_code == 202

    known, unknown = sink.calls[0][0]
    assert (known.caller.kind, "caller_kind_registered" in known.caller.attributes) == (DEFAULT_KIND, False)
    assert unknown.caller.kind == "nope"
    assert unknown.caller.attributes["caller_kind_registered"] == "false"
    assert any("caller kind not registered" in line and "nope" in line for line in warnings)


def test_without_a_default_kind_an_alert_without_a_kind_is_recorded_as_unknown():
    sink = FakeSink()
    client = _client(sink, _kinds(default=None))

    assert client.post(URL, json={"alerts": [_item()]}).status_code == 202
    [row] = sink.calls[0][0]
    assert (row.caller.kind, row.caller.attributes["caller_kind_registered"]) == ("unknown", "false")
    assert client.post(URL, json={"alerts": [_item(caller_kind=OTHER_KIND)]}).status_code == 202


def test_alert_rows_are_built_by_the_core_audit_record(monkeypatch):
    from codemie.service.integration_gateway import audit as core_audit

    seen = []
    real = core_audit.audit_record

    def spy(*args, **kwargs):
        seen.append(kwargs.get("source"))
        return real(*args, **kwargs)

    monkeypatch.setattr(alerts_module, "audit_record", spy)

    assert _client(FakeSink()).post(URL, json={"alerts": [_item()]}).status_code == 202
    assert seen == ["platform"]


def test_the_contract_alerts_schema_accepts_what_the_endpoint_accepts():
    check = validator("alerts.schema.json")
    assert not list(check.iter_errors({"alerts": [_item(), _item(caller_kind=OTHER_KIND)]}))
    minimal = {k: v for k, v in _item().items() if k in {"time", "platform", "kind", "destination"}}
    assert not list(check.iter_errors({"alerts": [minimal]}))


@pytest.mark.parametrize(
    "alerts",
    [
        [],
        [_item()] * 101,
        [{k: v for k, v in _item().items() if k != "kind"}],
        [_item(kind="git denied")],
        [_item(platform="p" * 65)],
        [_item(caller_kind="bad kind")],
    ],
)
def test_the_contract_alerts_schema_refuses_what_the_endpoint_refuses(alerts):
    assert list(validator("alerts.schema.json").iter_errors({"alerts": alerts}))
    assert _client(FakeSink()).post(URL, json={"alerts": alerts}).status_code == 422


def test_the_alerts_schema_names_every_field_of_the_endpoint_item():
    schema = validator("alerts.schema.json").schema
    item = schema["$defs"]["alert"]
    assert set(item["properties"]) == set(alerts_module.AlertItem.model_fields)
    assert set(item["required"]) == {
        name for name, field in alerts_module.AlertItem.model_fields.items() if field.is_required()
    }


def test_old_wire_field_names_are_ignored_not_stored():
    sink = FakeSink()
    item = _item(**{"atespace": "old-space", "actor_name": "old-actor"})

    assert _client(sink).post(URL, json={"alerts": [item]}).status_code == 202

    attributes = dict(sink.calls[0][0][0].caller.attributes)
    assert "atespace" not in attributes and "actor_name" not in attributes
