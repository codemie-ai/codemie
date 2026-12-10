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

"""Live-Postgres proof of the per-session rate source (EPMCDME-17196, Step 3, B1): the SQL of
`session_rates.effective_rates_join` on literal token groups and `session_dims` rows, in a transaction that is rolled
back (temporary tables stand in for `session_dims` and `session_sort_keys_control`). Skipped when `TEST_LOCAL_PG_URL`
is not set or unreachable."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import asyncpg
import pytest
import pytest_asyncio

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres import session_rates
from codemie.repository.cli_analytics.postgres.cost_key_sql import EFFECTIVE_RATES_JOIN, chained_rate, rates_params
from codemie.repository.cli_analytics.postgres.kind_masks import RATE_COLUMNS
from codemie.repository.cli_analytics.postgres.reader import positional

_LOCAL_PG_URL = os.environ.get("TEST_LOCAL_PG_URL", "")
pytestmark = [
    pytest.mark.skipif(not _LOCAL_PG_URL, reason="TEST_LOCAL_PG_URL is not set: no database to run against"),
    pytest.mark.asyncio,
]

# The catalog: every rate known, so a mixed row would show a catalog value.
_CATALOG = ModelRates(model="m", input=3e-6, output=1.5e-5, cache_read=3e-7, cache_write=3.75e-6, cache_write_1h=6e-6)
_ROUTE = "vertex_ai/claude-sonnet-4-5"
_PLAIN = "claude-sonnet-4-5-20250929"
_ROUTE_CATALOG = ModelRates(model=_ROUTE, input=3e-6, output=1.5e-5)
_TOL = 1e-15


@pytest_asyncio.fixture
async def conn():
    try:
        connection = await asyncpg.connect(_LOCAL_PG_URL)
    except (OSError, asyncpg.PostgresError) as exc:
        pytest.skip(f"local analytics Postgres is not reachable: {exc!r}")
    tx = connection.transaction()
    await tx.start()
    try:
        await connection.execute("CREATE TEMP TABLE session_dims (session_id text PRIMARY KEY, price_meta jsonb)")
        await connection.execute(
            "CREATE TEMP TABLE session_sort_keys_control (price_meta_enabled boolean NOT NULL DEFAULT false, "
            "price_meta_operator_disabled boolean NOT NULL DEFAULT false)"
        )
        await connection.execute("INSERT INTO session_sort_keys_control DEFAULT VALUES")
        yield connection
    finally:
        await tx.rollback()
        await connection.close()


def _meta(models: dict[str, dict[str, float]]) -> str:
    return json.dumps({"version": 1, "source": "litellm", "source_date": "2026-12-01", "models": models})


async def _rates(
    conn: asyncpg.Connection,
    groups: list[tuple[str, str]],
    metas: dict[str, str | None],
    catalog: list[ModelRates],
    *,
    enabled: bool = True,
) -> dict[tuple[str, str], asyncpg.Record]:
    """Per (session, model) group: its effective rate per kind after the chain, and `meta_bounded`."""
    for sid, meta in metas.items():
        await conn.execute("INSERT INTO session_dims VALUES ($1, $2::jsonb)", sid, meta)
    chained = ", ".join(f"{chained_rate(c)} AS {c}" for c in RATE_COLUMNS)
    sql = (
        "SELECT g.session_id, g.model_name, "  # noqa: S608 - code constants; values are bound
        f"{chained}, r.meta_bounded "
        "FROM unnest($sids::text[], $models::text[]) AS g(session_id, model_name) "
        f"{EFFECTIVE_RATES_JOIN} ORDER BY 1, 2"
    )
    params = {
        "sids": [s for s, _ in groups],
        "models": [m for _, m in groups],
        **rates_params(catalog),
        **session_rates.meta_params(enabled),
    }
    text, args = positional(sql, params)
    return {(r["session_id"], r["model_name"]): r for r in await conn.fetch(text, *args)}


def _values(row: ModelRates | asyncpg.Record) -> tuple[float | None, ...]:
    if isinstance(row, ModelRates):
        return tuple(getattr(row, c) for c in RATE_COLUMNS)
    return tuple(row[c] for c in RATE_COLUMNS)


async def test_a_meta_with_input_and_output_prices_the_cache_kinds_through_the_chain_inside_the_meta(conn) -> None:
    rows = await _rates(conn, [("s1", "m")], {"s1": _meta({"m": {"input": 1e-6, "output": 5e-6}})}, [_CATALOG])

    row = rows[("s1", "m")]
    # cache_read / cache_write / cache_write_1h fall back to the meta input, never to the catalog's cache rates
    assert _values(row) == pytest.approx((1e-6, 5e-6, 1e-6, 1e-6, 1e-6), abs=_TOL)
    assert row["meta_bounded"] is False


async def test_a_routed_group_name_finds_the_meta_entry_of_its_plain_name(conn) -> None:
    rows = await _rates(
        conn, [("s1", _ROUTE)], {"s1": _meta({_PLAIN: {"input": 2e-6, "output": 1e-5}})}, [_ROUTE_CATALOG]
    )

    assert _values(rows[("s1", _ROUTE)])[:2] == pytest.approx((2e-6, 1e-5), abs=_TOL)


async def test_a_session_without_a_meta_prices_from_the_catalog(conn) -> None:
    rows = await _rates(
        conn,
        [("s1", "m"), ("s2", "m")],
        {"s1": None, "s2": _meta({"other": {"input": 1e-6}})},
        [_CATALOG],
    )

    for sid in ("s1", "s2"):
        assert _values(rows[(sid, "m")]) == pytest.approx(_values(_CATALOG), abs=_TOL)
        assert rows[(sid, "m")]["meta_bounded"] is False


async def test_the_switch_off_prices_from_the_catalog(conn) -> None:
    assert await session_rates.price_meta_enabled(conn) is False
    rows = await _rates(
        conn, [("s1", "m")], {"s1": _meta({"m": {"input": 1e-6, "output": 5e-6}})}, [_CATALOG], enabled=False
    )

    assert _values(rows[("s1", "m")]) == pytest.approx(_values(_CATALOG), abs=_TOL)
    await conn.execute("UPDATE session_sort_keys_control SET price_meta_enabled = true")
    assert await session_rates.price_meta_enabled(conn) is True
    await conn.execute("UPDATE session_sort_keys_control SET price_meta_operator_disabled = true")
    assert await session_rates.price_meta_enabled(conn) is False  # the operator wins


async def test_a_meta_rate_far_below_the_catalog_falls_back_to_the_catalog_and_warns_once(conn) -> None:
    rows = await _rates(
        conn,
        [("s1", "m"), ("s2", "m")],
        {"s1": _meta({"m": {"input": 3e-8, "output": 1.5e-5}}), "s2": _meta({"m": {"input": 3e-6 * 0.2}})},
        [_CATALOG],
    )

    bounded = rows[("s1", "m")]
    assert _values(bounded) == pytest.approx(_values(_CATALOG), abs=_TOL)
    assert bounded["meta_bounded"] is True
    assert rows[("s2", "m")]["input"] == pytest.approx(6e-7, abs=_TOL)  # 5x below: within the bound
    flagged = [r for r in rows.values() if r["meta_bounded"]]
    with patch.object(session_rates.logger, "warning") as warning:
        session_rates.warn_bounded(len(flagged), len({r["session_id"] for r in flagged}))
        session_rates.warn_bounded(0, 0)  # nothing bounded: no warning
    (call,) = warning.call_args_list
    assert "rows=1 sessions=1" in call.args[0] and "e-0" not in call.args[0]  # counts, no prices


async def test_a_model_unknown_to_the_catalog_takes_the_meta_under_the_ceiling_only(conn) -> None:
    rows = await _rates(
        conn,
        [("s1", "new-model"), ("s2", "new-model")],
        {"s1": _meta({"new-model": {"input": 2e-6, "output": 8e-6}}), "s2": _meta({"new-model": {"input": 0.5}})},
        [_CATALOG],
    )

    assert _values(rows[("s1", "new-model")])[:2] == pytest.approx((2e-6, 8e-6), abs=_TOL)
    assert rows[("s1", "new-model")]["meta_bounded"] is False
    above = rows[("s2", "new-model")]
    assert _values(above) == (None,) * len(RATE_COLUMNS) and above["meta_bounded"] is True


async def test_a_meta_rate_for_a_kind_the_catalog_lacks_is_bounded_by_the_ceiling(conn) -> None:
    no_1h = ModelRates(model="m", input=3e-6, output=1.5e-5, cache_read=3e-7, cache_write=3.75e-6)
    rows = await _rates(
        conn,
        [("s1", "m"), ("s2", "m")],
        {
            "s1": _meta({"m": {"input": 3e-6, "output": 1.5e-5, "cache_write_1h": 0.5}}),  # above the ceiling
            "s2": _meta({"m": {"input": 3e-6, "output": 1.5e-5, "cache_write_1h": 6e-6}}),
        },
        [no_1h],
    )

    inflated = rows[("s1", "m")]
    assert inflated["meta_bounded"] is True
    assert inflated["cache_write_1h"] == pytest.approx(3.75e-6, abs=_TOL)  # the catalog's chain, not 0.5
    assert rows[("s2", "m")]["meta_bounded"] is False
    assert rows[("s2", "m")]["cache_write_1h"] == pytest.approx(6e-6, abs=_TOL)


async def test_a_zero_catalog_rate_bounds_the_meta_rate_by_the_ceiling_not_by_zero(conn) -> None:
    free_reads = ModelRates(model="m", input=3e-6, output=1.5e-5, cache_read=0.0)
    rows = await _rates(
        conn, [("s1", "m")], {"s1": _meta({"m": {"input": 3e-6, "output": 1.5e-5, "cache_read": 3e-7}})}, [free_reads]
    )

    assert rows[("s1", "m")]["meta_bounded"] is False
    assert rows[("s1", "m")]["cache_read"] == pytest.approx(3e-7, abs=_TOL)


_BOUND_CASES = [
    ((1e-6, 5e-6, None, None, None), (3e-6, 1.5e-5, 3e-7, 3.75e-6, 6e-6)),
    ((3e-8, 1.5e-5, None, None, None), (3e-6, 1.5e-5, 3e-7, 3.75e-6, 6e-6)),
    ((3e-5, None, None, None, None), (3e-6, None, None, None, None)),
    ((3.1e-5, None, None, None, None), (3e-6, None, None, None, None)),
    ((3e-6, None, None, None, 0.5), (3e-6, 1.5e-5, 3e-7, 3.75e-6, None)),
    ((3e-6, None, None, None, 6e-6), (3e-6, 1.5e-5, 3e-7, 3.75e-6, None)),
    ((3e-6, None, 3e-7, None, None), (3e-6, None, 0.0, None, None)),
    ((2e-6, 8e-6, None, None, None), (None, None, None, None, None)),
    ((0.5, None, None, None, None), (None, None, None, None, None)),
    ((0.0, 0.0, None, None, None), (3e-6, 1.5e-5, None, None, None)),
]


@pytest.mark.parametrize(("meta", "catalog"), _BOUND_CASES)
async def test_the_python_bound_decides_like_the_sql_bound(
    conn, meta: tuple[float | None, ...], catalog: tuple[float | None, ...]
) -> None:
    entry = {c: rate for c, rate in zip(RATE_COLUMNS, meta, strict=True) if rate is not None}
    rows = await _rates(conn, [("s1", "m")], {"s1": _meta({"m": entry})}, [ModelRates("m", *catalog)])

    assert session_rates.meta_within_bound(meta, catalog) is (not rows[("s1", "m")]["meta_bounded"])


async def test_a_stored_meta_that_skipped_the_ingest_check_is_ignored_and_never_raises(conn) -> None:
    """A negative, a number beyond float8 and a huge exponent are no rate: the entry prices from the catalog, not bounded."""
    metas = {
        "neg": '{"models": {"m": {"input": -1, "output": -0.5}}}',
        "huge": '{"models": {"m": {"input": 1e400, "output": 1e301}}}',
        "huge_int": '{"models": {"m": {"input": 1' + "0" * 400 + "}}}",
        "mixed": '{"models": {"m": {"input": 2e-6, "output": -1, "cache_read": 1e400}}}',
    }
    rows = await _rates(conn, [(sid, "m") for sid in metas], metas, [_CATALOG])

    for sid in ("neg", "huge", "huge_int"):
        assert _values(rows[(sid, "m")]) == pytest.approx(_values(_CATALOG), abs=_TOL)
        assert rows[(sid, "m")]["meta_bounded"] is False
    # only the usable rate counts: the unusable kinds are missing (cache reads chain to the meta input)
    mixed = rows[("mixed", "m")]
    assert mixed["meta_bounded"] is False and mixed["input"] == pytest.approx(2e-6, abs=_TOL)
    assert mixed["output"] is None and mixed["cache_read"] == pytest.approx(
        2e-6, abs=_TOL
    )  # chained from the meta input


@pytest.mark.parametrize("value", [-1, -1e-9, 0, 10**400, 1e301, 1e300, 3e-6, 0.5], ids=lambda v: f"rate={v!r}"[:24])
async def test_the_python_meta_rate_reads_a_stored_value_like_the_sql_cast(conn, value) -> None:
    from codemie.service.analytics.handlers.coding_agent_pricing import _meta_rates

    await conn.execute("INSERT INTO session_dims VALUES ('s', $1::jsonb)", json.dumps({"m": {"input": value}}))
    sql_value = await conn.fetchval(
        f"SELECT pv.input FROM session_dims d, LATERAL (SELECT d.price_meta -> 'm' AS v) pm, "  # noqa: S608
        f"LATERAL (SELECT {session_rates._meta_rate('input')} AS input) pv"
    )
    python_value = _meta_rates({"input": value})[0]

    assert (sql_value is None) == (python_value is None)
    if python_value is not None:
        assert sql_value == pytest.approx(python_value, rel=1e-12, abs=_TOL)
