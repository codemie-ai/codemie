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


"""The shared Formula vectors (EPMCDME-17196, A3 / B2): `tests/fixtures/cost-vectors.json` is a verbatim copy of the
codemie-code source (`src/utils/__tests__/fixtures/cost-vectors.json`); every vector's rates and tokens are priced by
the Python pricer (`CatalogPricer`) and by the SQL one (`priced_row_exprs`), each fed the rates the way production
feeds them (the catalog entry for Python, `model_rates_for` of it for SQL), and both must give the vector's cost and
status. The SQL half needs `TEST_LOCAL_PG_URL`."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres.kind_masks import RATE_COLUMNS
from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts, model_rates_for
from tests.codemie.repository.cli_analytics.postgres.test_cost_row_sql import _sql_price

_VECTORS = json.loads((Path(__file__).parents[4] / "fixtures" / "cost-vectors.json").read_text())
_MODEL = "vector-model"
_PRICING = "codemie.service.analytics.handlers.coding_agent_pricing"
_COST_FIELDS = {
    "input": "input",
    "output": "output",
    "cache_read": "cache_read_input_token_cost",
    "cache_write": "cache_creation_input_token_cost",
    "cache_write_1h": "cache_creation_input_token_cost_above_1hr",
}
_CASES = [pytest.param(v, id=v["name"]) for v in _VECTORS["vectors"]]


def _counts(tokens: dict[str, int]) -> dict[str, int]:
    """The vector's tokens as `TokenCounts` fields: `cache_write` is the total write, `cache_write_1h` its 1h part."""
    return {
        "input": tokens["input"],
        "output": tokens["output"],
        "cache_read": tokens["cache_read"],
        "cache_creation": tokens["cache_write"],
        "cache_1h": tokens["cache_write_1h"],
    }


def _entry(rates: dict[str, float]) -> SimpleNamespace:
    """A catalog tariff with exactly the vector's rates (an absent key is a missing rate, not 0)."""
    return SimpleNamespace(**{field: rates.get(key) for key, field in _COST_FIELDS.items()})


def _python(vector: dict[str, Any]) -> tuple[float | None, str]:
    with patch(f"{_PRICING}.lookup_cost_config", return_value=_entry(vector["rates"])):
        pricer = CatalogPricer()
        counts = TokenCounts(**_counts(vector["tokens"]))
        cost, missing = pricer.price_flagged(_MODEL, counts)
        some = pricer.prices_some_usage(_MODEL, counts)
    status = "unpriced" if missing and not some else "partial" if missing else "priced"
    return (None if status == "unpriced" else cost), status


def _sql_rates(vector: dict[str, Any]) -> tuple[float | None, ...]:
    with patch(f"{_PRICING}.lookup_cost_config", return_value=_entry(vector["rates"])):
        rates: ModelRates = model_rates_for(_MODEL)
    return tuple(getattr(rates, c) for c in RATE_COLUMNS)


def test_the_fixture_is_the_codemie_code_copy() -> None:
    assert _VECTORS["vectors_version"] == 1
    assert _VECTORS["_source"].startswith("codemie-code src/utils/__tests__/fixtures/cost-vectors.json")
    assert len(_VECTORS["vectors"]) >= 15


@pytest.mark.parametrize("vector", _CASES)
def test_the_python_pricer_follows_the_shared_vector(vector: dict[str, Any]) -> None:
    cost, status = _python(vector)

    assert status == vector["status"]
    if vector["cost_usd"] is None:
        assert cost is None
    else:
        assert cost == pytest.approx(vector["cost_usd"], abs=1e-12)


@pytest.mark.skipif(not os.environ.get("TEST_LOCAL_PG_URL"), reason="TEST_LOCAL_PG_URL is not set: no database")
@pytest.mark.asyncio
@pytest.mark.parametrize("vector", _CASES)
async def test_the_sql_pricer_follows_the_shared_vector(vector: dict[str, Any]) -> None:
    cost, status = await _sql_price(_sql_rates(vector), _counts(vector["tokens"]))

    assert status == vector["status"]
    if vector["cost_usd"] is None:
        assert cost is None
    else:
        assert cost == Decimal(repr(vector["cost_usd"])).quantize(Decimal("1e-9"))
