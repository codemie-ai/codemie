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

"""Funding and personal-billed buckets: a breakdown of the total cost (EPMCDME-16849 items 7-8; since EPMCDME-17260
the total counts the Personal-paid sessions too, so the personal-billed bucket is part of it, not added to it).

The fake reader of the spend-scope test answers the model rows and the bucket rows (every session, its funding route
and billing class). The bucket keys are additive: stripping them
gives exactly the response the handler built before. Each response is also rendered through the router's real
`_respond` / `_metadata`, so a field the response models do not declare would be missing from the JSON.
"""

import json
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from codemie.rest_api.models.cli_analytics import (
    LocalAnalyticsCostResponse,
    LocalAnalyticsEfficiencyResponse,
    LocalAnalyticsOverviewResponse,
    LocalAnalyticsRepositoriesResponse,
    LocalAnalyticsUsersResponse,
)
from codemie.rest_api.routers.cli_analytics import _metadata, _respond
from tests.codemie.repository.cli_analytics.support.grouped_money import without_buckets
from tests.codemie.service.analytics.handlers.test_cli_analytics_spend_scope import (
    CORPORATE_COST,
    PERSONAL_COST,
    SESSIONS,
    catalog,
    handler_over,
    make_filter,
)

ROUTES = ("api_based", "subscription", "unknown")
BUCKET_KEYS = {"cost_usd", "session_count", "cost_incomplete", "unpriced_models"}
NEW_KEYS = {"funding", "personal_billed", "models_without_spend"}
# EPMCDME-17152: same-scope pricing of each row's own amount, derived from the same grouped rows as the buckets
ROW_PRICING_KEYS = {"cost_incomplete", "unpriced_models", "cost_unknown"}
UNPRICED = "mystery-model"

# (handler call, response model, rows that carry their own buckets)
ENDPOINTS = {
    "overview": (lambda h, f: h.get_overview(f), LocalAnalyticsOverviewResponse, ()),
    "cost": (lambda h, f: h.get_cost(f), LocalAnalyticsCostResponse, ("cost_by_user", "cost_by_model")),
    "users": (lambda h, f: h.get_users(f, None, None), LocalAnalyticsUsersResponse, ("rows",)),
    "repositories": (
        lambda h, f: h.get_repositories(f, 0, 50, include_branches=False),
        LocalAnalyticsRepositoriesResponse,
        ("rows",),
    ),
    "repositories_branches": (
        lambda h, f: h.get_repositories(f, 0, 50, include_branches=True),
        LocalAnalyticsRepositoriesResponse,
        ("rows",),
    ),
    "efficiency": (lambda h, f: h.get_efficiency(f), LocalAnalyticsEfficiencyResponse, ()),
}


def _bucket(cost, sessions, unpriced=()):
    return {
        "cost_usd": pytest.approx(cost),
        "session_count": sessions,
        "cost_incomplete": bool(unpriced),
        "unpriced_models": list(unpriced),
    }


def _strip(value):
    """The response without the additive bucket keys."""
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in NEW_KEYS | ROW_PRICING_KEYS}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


# The Overview splits Est. Cost by subscription class, read from the rows the bucket rows come from, so these two move
# with them by design (test_cli_analytics_spend_scope covers them).
OVERVIEW_SPLIT_KEYS = ("api_cost_usd", "subscription_cost_usd")


def _without_overview_split(name, data):
    if name != "overview":
        return data
    return {**data, "kpis": {k: v for k, v in data["kpis"].items() if k not in OVERVIEW_SPLIT_KEYS}}


async def _call(name, sessions, *, no_bucket_rows=False):
    handler, _ = handler_over(sessions)
    if no_bucket_rows:
        handler._repo.get_session_funding_costs = AsyncMock(return_value=[])
        priced = handler._repo.get_cost_money

        async def spend_money(f, rates, buckets=True):
            return without_buckets(await priced(f, rates))

        handler._repo.get_cost_money = spend_money
    call, model, _ = ENDPOINTS[name]
    with catalog():
        result = await call(handler, make_filter())
    return result[0], result[1], model


def _rendered(data, pricer, model) -> dict:
    metadata = _metadata(0, None, pricer.unpriced, pricer.catalog_source, datetime(2026, 12, 31))
    return json.loads(_respond({"data": data, "metadata": metadata}, model).body)


def _total(row: dict) -> float:
    return row["kpis"]["total_cost_usd"] if "kpis" in row else row["cost_usd"]


# (a) a personal-billed session is its own bucket and counts in the total


@pytest.mark.asyncio
async def test_personal_billed_sessions_are_their_own_bucket_and_count_in_the_total():
    data, _, _ = await _call("cost", SESSIONS)

    assert data["kpis"]["total_cost_usd"] == pytest.approx(CORPORATE_COST + PERSONAL_COST)
    assert data["kpis"]["total_sessions"] == 3  # activity counts the personal-billed sessions
    assert data["personal_billed"] == _bucket(PERSONAL_COST, 2)
    assert data["funding"] == {
        "api_based": _bucket(CORPORATE_COST, 1),
        "subscription": _bucket(2.0, 1),
        "unknown": _bucket(1.0, 1),  # no claim (NULL) reads unknown
    }
    users = {r["developer_name"]: r for r in data["cost_by_user"]}
    assert users["bob"]["cost_usd"] == pytest.approx(PERSONAL_COST)
    assert users["bob"]["personal_billed"] == _bucket(PERSONAL_COST, 2)
    assert users["alice"]["personal_billed"] == _bucket(0.0, 0)


# the shared-model fixture, plus a personal-only model and a personal session with a blank normalized model
EXTRA_MODELS = {
    **SESSIONS,
    "pers3": {**SESSIONS["pers1"], "model": UNPRICED},
    "pers4": {**SESSIONS["pers1"], "model": ""},
}


@pytest.mark.parametrize("sessions", [SESSIONS, EXTRA_MODELS], ids=["shared-model", "personal-only+blank-model"])
@pytest.mark.parametrize("name", list(ENDPOINTS))
@pytest.mark.asyncio
async def test_the_bucket_rows_change_no_existing_field(name, sessions):
    """Golden compare: the existing fields are what the handler answers with no bucket rows at all."""
    with_buckets, _, _ = await _call(name, sessions)
    baseline, _, _ = await _call(name, sessions, no_bucket_rows=True)

    assert _strip(_without_overview_split(name, with_buckets)) == _strip(_without_overview_split(name, baseline))


# (b) per-entity grouping consistency: the total is the priced total of every funding bucket, personal-billed in it


@pytest.mark.parametrize("name", list(ENDPOINTS))
@pytest.mark.asyncio
async def test_the_total_is_the_priced_total_of_each_entity_and_holds_the_personal_billed_cost(name):
    data, _, _ = await _call(name, SESSIONS)
    _, _, row_keys = ENDPOINTS[name]
    entities = [data] if "kpis" in data and "total_cost_usd" in data["kpis"] else []
    entities += [row for key in row_keys for row in data[key]]

    assert entities
    for entity in entities:
        priced_total = sum(entity["funding"][route]["cost_usd"] for route in ROUTES)
        assert _total(entity) == pytest.approx(priced_total)
        assert entity["personal_billed"]["cost_usd"] <= _total(entity) + 1e-9
    assert sum(data["funding"][route]["cost_usd"] for route in ROUTES) == pytest.approx(CORPORATE_COST + PERSONAL_COST)


# (c) an unpriced model flags only the buckets it is in, never a bare 0


@pytest.mark.asyncio
async def test_an_unpriced_model_flags_only_its_own_buckets():
    sessions = {**SESSIONS, "pers1": {**SESSIONS["pers1"], "model": UNPRICED}}
    data, pricer, model = await _call("cost", sessions)

    assert data["funding"]["subscription"] == _bucket(0.0, 1, [UNPRICED])
    assert data["funding"]["api_based"] == _bucket(CORPORATE_COST, 1)
    assert data["funding"]["unknown"] == _bucket(1.0, 1)
    assert data["personal_billed"] == _bucket(1.0, 2, [UNPRICED])
    # the Personal-paid model is in the total, so the metadata names it as unpriced
    body = _rendered(data, pricer, model)
    assert (body["metadata"]["unpriced_models"], body["metadata"]["cost_incomplete"]) == ([UNPRICED], True)
    # a model row's buckets describe that model alone: the priced Personal-paid session, not the unpriced one
    by_model = {r["model_name"]: r for r in body["data"]["cost_by_model"]}
    assert by_model["claude-haiku"]["personal_billed"] == _bucket(1.0, 1)


@pytest.mark.asyncio
async def test_a_bucket_names_an_unpriced_model_and_its_route_once_by_the_plain_name():
    sessions = {
        **SESSIONS,
        "pers1": {**SESSIONS["pers1"], "model": "claude-x"},
        "pers2": {**SESSIONS["pers2"], "model": "vertex_ai/claude-x"},
    }
    data, _, _ = await _call("cost", sessions)

    assert data["personal_billed"]["unpriced_models"] == ["claude-x"]


@pytest.mark.asyncio
async def test_a_personal_only_model_is_a_cost_by_model_row_and_a_blank_model_is_never_a_row():
    data, pricer, model = await _call("cost", EXTRA_MODELS)

    body = _rendered(data, pricer, model)["data"]
    # a Personal-paid model counts like any other (EPMCDME-17260): no model is left without a cost row
    assert [r["model_name"] for r in body["cost_by_model"]] == ["claude-haiku", UNPRICED]  # no blank model row
    assert body["models_without_spend"] == []
    row = body["cost_by_model"][1]
    assert row["cost_usd"] == 0.0
    assert row["personal_billed"] == _bucket(0.0, 1, [UNPRICED])
    assert row["funding"]["subscription"] == _bucket(0.0, 1, [UNPRICED])


@pytest.mark.asyncio
async def test_an_unpriced_spend_model_marks_the_metadata_incomplete():
    sessions = {**SESSIONS, "corp": {**SESSIONS["corp"], "model": UNPRICED}}
    data, pricer, model = await _call("overview", sessions)

    body = _rendered(data, pricer, model)
    assert (body["metadata"]["unpriced_models"], body["metadata"]["cost_incomplete"]) == ([UNPRICED], True)
    assert body["data"]["funding"]["api_based"]["cost_incomplete"] is True
    assert body["data"]["personal_billed"] == _bucket(PERSONAL_COST, 2)


# (e) the router's real `_respond` keeps every new field, also on an empty selection


def _assert_buckets(entity: dict) -> None:
    assert set(entity["funding"]) == set(ROUTES)
    for bucket in (*entity["funding"].values(), entity["personal_billed"]):
        assert set(bucket) == BUCKET_KEYS


@pytest.mark.parametrize("sessions", [SESSIONS, {}], ids=["sessions", "empty"])
@pytest.mark.parametrize("name", list(ENDPOINTS))
@pytest.mark.asyncio
async def test_the_serialized_response_keeps_the_bucket_and_metadata_fields(name, sessions):
    data, pricer, model = await _call(name, sessions)
    _, _, row_keys = ENDPOINTS[name]

    body = _rendered(data, pricer, model)

    assert body["metadata"]["cost_incomplete"] is False
    _assert_buckets(body["data"])
    rows = [row for key in row_keys for row in body["data"][key]]
    assert bool(rows) == bool(sessions and row_keys)
    for row in rows:
        _assert_buckets(row)
    if not sessions:
        assert body["data"]["personal_billed"] == _bucket(0.0, 0)


# (g) the SQL-grouped rows convert to the same buckets as the priced rows


def _priced(session, route, personal, cost, missing=False, model="m"):
    return {
        "session_id": session,
        "model": model,
        "normalized_model_name": model,
        "funding_route": route,
        "personal_billed": personal,
        "cost_usd": cost,
        "missing": missing,
    }


def _groups_from(priced):
    """The `CostGroup` rows the SQL would return for the same priced rows: one per route and one per billing class."""
    from codemie.repository.cli_analytics.ports import CostGroup

    def group(keys, rows):
        unpriced = tuple(sorted({r["model"] for r in rows if r["missing"]}))
        return CostGroup(
            keys=keys,
            cost_usd=float(sum(r["cost_usd"] for r in rows)),
            cache_read_cost_usd=0.0,
            session_count=len({r["session_id"] for r in rows}),
            unpriced_models=unpriced,
            cost_incomplete=bool(unpriced),
        )

    routes = [
        group({"funding_route": route}, rows)
        for route in ROUTES
        if (rows := [r for r in priced if r["funding_route"] == route])
    ]
    personal = [
        group({"personal_billed": flag}, rows)
        for flag in (True, False)
        if (rows := [r for r in priced if r["personal_billed"] is flag])
    ]
    return routes, personal


BUCKET_FIXTURES = {
    "mixed": [
        _priced("a", "api_based", False, 1.5),
        _priced("b", "subscription", True, 2.0),
        _priced("c", "api_based", True, 0.25, missing=True, model="mystery-model"),
    ],
    "one route only": [_priced("a", "unknown", False, 3.0)],
    "no personal": [_priced("a", "api_based", False, 1.0), _priced("b", "subscription", False, 2.0)],
    "nothing": [],
}


@pytest.mark.parametrize("name", BUCKET_FIXTURES)
def test_buckets_from_groups_equals_buckets_on_fixture(name):
    from codemie.service.analytics.handlers.funding_buckets import buckets, buckets_from_groups

    priced = BUCKET_FIXTURES[name]
    routes, personal = _groups_from(priced)

    assert buckets_from_groups(routes, personal) == buckets(priced)


def test_zero_cost_int_serialises_as_float():
    from codemie.repository.cli_analytics.ports import CostGroup
    from codemie.service.analytics.handlers.funding_buckets import buckets_from_groups

    zero = CostGroup({"funding_route": "api_based"}, 0, 0, 1, (), False)

    result = buckets_from_groups([zero], [])

    assert result["funding"]["api_based"]["cost_usd"] == 0.0
    assert isinstance(result["funding"]["api_based"]["cost_usd"], float)
    assert isinstance(result["personal_billed"]["cost_usd"], float)


# ── Stage D: the funding rows read the stored cost like the Sessions list (one per-row rule) ──────────────────────


def _bucket_row(session_id, model, cost, status, **tokens):
    return {
        "session_id": session_id,
        "model_name": model,
        "normalized_model_name": model,
        "funding_route": "api_based",
        "personal_billed": False,
        "stored_cost_usd": cost,
        "price_status": status,
        **({"input_tokens": 1_000_000} | tokens),
    }


def _priced_rows(rows):
    from codemie.service.analytics.handlers.funding_buckets import price_bucket_rows
    from tests.codemie.service.analytics.handlers.test_cli_analytics_handler import _two_model_catalog

    with _two_model_catalog():
        return price_bucket_rows(rows)


def test_funding_rows_use_the_stored_cost_and_its_flag():
    from codemie.service.analytics.handlers.funding_buckets import pricing_of_rows

    priced = _priced_rows(
        [
            _bucket_row("a", "claude-haiku", 7.5, "priced"),  # live 1.0
            _bucket_row("b", "claude-opus-5", 0.25, "partial"),
            _bucket_row("c", "claude-haiku", None, None),  # live 1.0
        ]
    )

    assert [r["cost_usd"] for r in priced] == [pytest.approx(7.5), pytest.approx(0.25), pytest.approx(1.0)]
    assert [r["missing"] for r in priced] == [False, True, False]
    assert all(r["priced"] for r in priced)
    assert pricing_of_rows(priced)["unpriced_models"] == ["claude-opus-5"]


def test_a_stored_priced_row_of_a_dropped_model_is_neither_missing_nor_unpriced_evidence_lost():
    (row,) = _priced_rows([_bucket_row("a", "definitely-not-a-real-model-xyz-9999", 3.0, "priced")])

    assert row["cost_usd"] == pytest.approx(3.0)
    assert row["missing"] is False and row["priced"] is True  # the frozen amount and its flag come from one source


def test_a_stored_unpriced_row_prices_live_and_a_zero_token_stored_row_is_no_evidence():
    unpriced, idle = _priced_rows(
        [
            _bucket_row("a", "definitely-not-a-real-model-xyz-9999", None, "unpriced"),
            _bucket_row("b", "claude-haiku", 0.0, "priced", input_tokens=0),
        ]
    )

    assert unpriced["cost_usd"] == 0 and unpriced["missing"] is True and unpriced["priced"] is False
    assert idle["cost_usd"] == 0 and idle["missing"] is False and idle["priced"] is False
