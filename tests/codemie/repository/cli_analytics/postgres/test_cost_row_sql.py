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

"""The stored-cost builder shared by the group rows and the day rows (EPMCDME-17196, Stage B)."""

from __future__ import annotations

import re
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest

from codemie.repository.cli_analytics.postgres import cost_key_sql
from codemie.repository.cli_analytics.postgres.cost_row_sql import (
    PricedExprs,
    day_row_as_group,
    priced_row_exprs,
)
from codemie.repository.cli_analytics.postgres.kind_masks import KIND_TOKENS, RATE_COLUMNS

PRICE_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cache_creation_5m_tokens",
    "cache_creation_1h_tokens",
)


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_status_case_orders_unpriced_partial_priced() -> None:
    status = _flat(priced_row_exprs("g", "g.model_name").status)
    unpriced, priced = cost_key_sql.unpriced_test(), cost_key_sql.priced_test()

    assert status == _flat(
        f"CASE WHEN {unpriced} AND NOT {priced} THEN 'unpriced' WHEN {unpriced} THEN 'partial' ELSE 'priced' END"
    )


def test_cost_is_null_for_unpriced_and_rounded_to_nine_decimals() -> None:
    cost = _flat(priced_row_exprs("g", "g.model_name").cost)
    unpriced, priced = cost_key_sql.unpriced_test(), cost_key_sql.priced_test()

    assert cost.startswith(f"CASE WHEN {unpriced} AND NOT {priced} THEN NULL ELSE ")
    assert f"round(({cost_key_sql.cost_terms()})::numeric, 9)" in cost
    assert "ELSE 0" not in cost.split("THEN NULL", 1)[0]


def test_the_cache_read_cost_is_the_cache_read_term_null_for_unpriced_rounded_and_capped_like_the_cost() -> None:
    # EPMCDME-18941: the cache-read cost is stored next to the cost, at the same rates; capped at COST_MAX like the
    # cost, so a mis-scaled rate cannot overflow `priced_cache_read_cost_usd numeric(20, 9)` and fail the batch
    from codemie.repository.cli_analytics.postgres.cost_row_sql import COST_MAX

    unpriced, priced = cost_key_sql.unpriced_test(), cost_key_sql.priced_test()
    for rel in ("g", "x"):
        exprs = priced_row_exprs(rel, f"{rel}.model_name")
        rounded = f"round(({cost_key_sql.cache_read_term()})::numeric, 9)"
        expected = (
            f"CASE WHEN {unpriced} AND NOT {priced} THEN NULL "
            f"ELSE nullif(least(coalesce({rounded}, -1), {COST_MAX}::numeric), -1) END"
        )
        assert exprs.cache_read == (expected if rel == "g" else re.sub(r"\bg\.", "x.", expected))


def test_the_cache_split_clamp_text_is_present_for_the_group_and_the_day_shim() -> None:
    exprs = priced_row_exprs("g", "g.model_name")
    for tokens in KIND_TOKENS:
        assert tokens in exprs.cost
    assert "least(coalesce(g.cache_creation_1h_tokens, 0), g.cache_creation_tokens)" in exprs.cost
    shim = _flat(day_row_as_group("u"))
    for column in ("cache_creation_5m_tokens", "cache_creation_1h_tokens"):
        assert f"coalesce(u.{column}, 0) AS {column}" in shim


def test_the_shim_coalesces_every_token_column_and_the_model() -> None:
    shim = _flat(day_row_as_group("u"))

    assert "coalesce(u.model, '') AS model_name" in shim
    for column in PRICE_COLUMNS:
        assert f"coalesce(u.{column}, 0) AS {column}" in shim


def test_group_form_and_other_alias_form_differ_only_in_the_alias() -> None:
    group = priced_row_exprs("g", "g.model_name")
    other = priced_row_exprs("x", "x.model_name")

    assert isinstance(group, PricedExprs)
    assert other.cost == re.sub(r"\bg\.", "x.", group.cost)
    assert other.status == re.sub(r"\bg\.", "x.", group.status)
    assert other.cache_read == re.sub(r"\bg\.", "x.", group.cache_read)
    assert "x.model_name" in other.rates_join and "g.model_name" in group.rates_join


def test_the_existing_cost_builders_are_unchanged() -> None:
    from tests.codemie.repository.cli_analytics.postgres.test_cost_key_sql import (
        _GROUPS_SQL_DIGEST,
        _SESSION_SQL_DIGEST,
        _digest,
    )

    assert _digest(cost_key_sql.session_cost_key_sql()) == _SESSION_SQL_DIGEST
    assert _digest(cost_key_sql.cost_key_from_groups_sql()) == _GROUPS_SQL_DIGEST


def _day_and_group_forms() -> tuple[str, str, PricedExprs]:
    """The day UPDATE and the group upsert, both built from the one builder."""
    from codemie.repository.cli_analytics.postgres.cost_row_sql import DAY_PRICING_SQL
    from codemie.repository.cli_analytics.postgres.session_sort_keys import SORT_KEYS_SQL

    return _flat(DAY_PRICING_SQL), _flat(SORT_KEYS_SQL), priced_row_exprs("g", "g.model_name")


def test_day_and_group_statements_embed_the_same_cost_and_status_text() -> None:
    day, group, exprs = _day_and_group_forms()

    for text in (day, group):
        assert _flat(exprs.cost) in text and _flat(exprs.status) in text
        assert _flat(exprs.cache_read) in text  # the cache-read cost is stored next to the cost


def test_cache_split_5m_1h_is_priced_by_the_same_clamped_kind_terms_on_both_forms() -> None:
    exprs = priced_row_exprs("g", "g.model_name")
    # 5m + 1h split: the 1h kind is its own term with its own rate, the 5m remainder goes to cache_write
    assert "r.cache_write_1h IS NULL" in exprs.status and "r.cache_write IS NULL" in exprs.status
    shim = _flat(day_row_as_group("u"))
    assert "coalesce(u.cache_creation_5m_tokens, 0) AS cache_creation_5m_tokens" in shim
    assert "coalesce(u.cache_creation_1h_tokens, 0) AS cache_creation_1h_tokens" in shim


def test_cache_write_without_a_split_is_priced_as_the_5m_kind_on_both_forms() -> None:
    # no split: both split columns are NULL (group sums) or 0 (shim), the clamp coalesces them, so the whole
    # cache_creation_tokens is the unsplit remainder priced at cache_write
    exprs = priced_row_exprs("g", "g.model_name")
    assert (
        "coalesce(g.cache_creation_5m_tokens, 0)" in exprs.cost
        and "coalesce(g.cache_creation_1h_tokens, 0)" in exprs.cost
    )
    assert (
        "g.cache_creation_tokens - least(coalesce(g.cache_creation_1h_tokens, 0), g.cache_creation_tokens)"
        in exprs.cost
    )
    assert "coalesce(u.cache_creation_tokens, 0) AS cache_creation_tokens" in _flat(day_row_as_group("u"))


def test_subagent_totals_only_rows_and_null_token_columns_read_as_zero_on_the_day_form() -> None:
    # a totals-only row carries the four base counts only; every price column of a day row may be NULL
    shim = _flat(day_row_as_group("u"))
    for column in PRICE_COLUMNS:
        assert f"coalesce(u.{column}, 0) AS {column}" in shim
    assert "coalesce(u.model, '') AS model_name" in shim
    # the group form reads the totals rows the same way: the base counts coalesced, the split left NULL
    from codemie.repository.cli_analytics.postgres import cost_key_sql

    totals = _flat(cost_key_sql.model_token_groups(normalized=False))
    assert (
        "coalesce(u.input_tokens, 0)" in totals and "u.cache_creation_5m_tokens, u.cache_creation_1h_tokens" in totals
    )


def test_known_difference_clamp_is_applied_per_row_of_the_relation() -> None:
    # a day row clamps its own split against its own cache write; a group clamps the summed split against the
    # summed write, so odd data (split above the write) can price differently. The builder text is the same.
    assert (
        "least(coalesce(g.cache_creation_1h_tokens, 0), g.cache_creation_tokens)" in priced_row_exprs("g", "g.m").cost
    )


def test_known_difference_rounding_is_once_per_row_not_once_per_session() -> None:
    day, group, _ = _day_and_group_forms()
    # each stored row is rounded to 9 decimals on its own: N day rows differ from the group by at most N * 5e-10.
    # Two rounds per row: the cache-read cost is stored next to the cost (EPMCDME-18941), each rounded once.
    assert day.count("round((") == 2 and group.count("round((") >= 2


def test_known_difference_row_set_day_rows_are_per_scope_and_group_rows_per_model() -> None:
    day, group, _ = _day_and_group_forms()
    assert "u.scope_name = g.scope_name" in day and "u.agent_id = g.agent_id" in day
    assert "scope_name" not in group.split("mg_upsert AS (", 1)[1].split("mg_delete AS (", 1)[0]


def test_known_difference_retention_deletes_day_rows_but_the_group_cost_is_kept() -> None:
    from codemie.repository.cli_analytics.postgres.session_sort_keys import SORT_KEYS_SQL

    # the group upsert never reads session_usage cost columns: it prices from the tokens, so a purged day leaves it
    assert "u.priced_cost_usd" not in SORT_KEYS_SQL and "priced_cost_usd FROM session_usage" not in SORT_KEYS_SQL


# --- the cap of a stored cost (numeric(20, 9) must never overflow) ---------------------------------------------------


def test_the_cost_cap_is_the_largest_value_of_numeric_20_9() -> None:
    from decimal import Decimal

    from codemie.repository.cli_analytics.postgres.cost_row_sql import COST_MAX

    # 20 digits in all, 9 after the point: 11 before it, all nines.
    assert Decimal(COST_MAX) == Decimal(10) ** 11 - Decimal("1e-9")
    assert len(COST_MAX.replace(".", "")) == 20 and len(COST_MAX.split(".")[1]) == 9


def test_every_stored_cost_is_capped_and_the_unpriced_branch_stays_null() -> None:
    from codemie.repository.cli_analytics.postgres.cost_row_sql import COST_MAX

    for rel in ("g", "x"):
        cost = _flat(priced_row_exprs(rel, f"{rel}.model_name").cost)
        # NULL only for an unpriced row; the cap keeps a NULL a NULL (a bare LEAST would return the cap for it)
        assert cost.startswith("CASE WHEN ") and " THEN NULL ELSE " in cost
        assert "nullif(least(coalesce(round(" in cost
        assert f"{COST_MAX}::numeric), -1)" in cost
        assert cost.count(COST_MAX) == 1


def test_group_and_day_statements_carry_the_same_capped_cost() -> None:
    day, group, exprs = _day_and_group_forms()
    assert _flat(exprs.cost) in day and _flat(exprs.cost) in group
    assert "least(coalesce(" in day and "least(coalesce(" in group


# --- the key columns of session_usage, one list for the day pass and the carry-over join ----------------------------


def _session_usage_create() -> str:
    import pathlib

    versions = pathlib.Path(__file__).resolve().parents[5] / "src/external/alembic_cli_analytics/versions"
    text = next(versions.glob("a1c1a0000006_*.py")).read_text(encoding="utf-8")
    match = re.search(r"CREATE TABLE session_usage \((.*?)\n    \)", text, re.S)
    assert match, "the session_usage CREATE TABLE of a1c1a0000006 moved"
    return match.group(1)


def test_the_key_columns_are_the_primary_key_of_session_usage_and_all_not_null() -> None:
    from codemie.repository.cli_analytics.postgres.cost_row_sql import SESSION_USAGE_KEY_COLUMNS

    create = _session_usage_create()
    primary_key = re.search(r"PRIMARY KEY \(([^)]*)\)", create)
    assert primary_key
    assert tuple(c.strip() for c in primary_key.group(1).split(",")) == SESSION_USAGE_KEY_COLUMNS
    for column in SESSION_USAGE_KEY_COLUMNS:
        assert re.search(rf"^\s*{column}\s+\w+\s+NOT NULL", create, re.M), f"{column} is no longer NOT NULL"


def test_the_rollup_rebuild_and_the_day_pass_share_the_one_key_list() -> None:
    from codemie.repository.cli_analytics.postgres import rollups
    from codemie.repository.cli_analytics.postgres.cost_row_sql import DAY_PRICING_SQL, SESSION_USAGE_KEY_COLUMNS

    assert rollups._USAGE_KEY_COLUMNS is SESSION_USAGE_KEY_COLUMNS
    day = _flat(DAY_PRICING_SQL)
    for column in SESSION_USAGE_KEY_COLUMNS:
        assert f"u.{column} = g.{column}" in day and f"d.{column}" in day


def test_the_carry_over_join_is_plain_equality_on_the_keys_and_null_safe_on_the_tokens() -> None:
    from codemie.repository.cli_analytics.postgres import rollups
    from codemie.repository.cli_analytics.postgres.cost_row_sql import PRICE_TOKEN_COLUMNS, SESSION_USAGE_KEY_COLUMNS

    join = rollups._KEEP_OLD_COST
    for column in SESSION_USAGE_KEY_COLUMNS:  # not null, so hashable: IS NOT DISTINCT FROM would force a nested loop
        assert f"o.{column} = a.{column}" in join and f"o.{column} IS NOT DISTINCT FROM" not in join
    for column in PRICE_TOKEN_COLUMNS:  # nullable
        assert f"o.{column} IS NOT DISTINCT FROM a.{column}" in join
    assert join.count(" AND ") + 1 == len(SESSION_USAGE_KEY_COLUMNS) + len(PRICE_TOKEN_COLUMNS)


# The shared rate chain (EPMCDME-17196): a missing 1h rate falls back to cache_write, then to input; a missing
# cache_write or cache_read rate to input. Python (`CatalogPricer`) and SQL (`priced_row_exprs`) price the same row to
# the same numeric(20,9) value and both call it partial.
_NO_1H_RATES = (1.0e-6, 5.0e-6, 0.10e-6, 1.25e-6, None)
_NO_CACHE_RATES = (3.0e-6, 15.0e-6, None, None, None)
_CHAIN_CASES = [
    pytest.param(_NO_1H_RATES, {"cache_creation": 1_000, "cache_1h": 1_000}, id="1h-at-cache-write"),
    pytest.param(_NO_1H_RATES, {"input": 7, "cache_creation": 1_000, "cache_5m": 300, "cache_1h": 700}, id="split"),
    pytest.param(_NO_CACHE_RATES, {"cache_read": 1_000}, id="cache-read-at-input"),
    pytest.param(_NO_CACHE_RATES, {"input": 3, "cache_creation": 1_000, "cache_1h": 400}, id="writes-at-input"),
]


def _python_price(rates: tuple[float | None, ...], counts: dict[str, int]) -> tuple[Decimal, str]:
    from codemie.configs.llm_config import CostConfig
    from codemie.service.analytics.handlers.coding_agent_pricing import CatalogPricer, TokenCounts

    entry = MagicMock()
    entry.deployment_name, entry.base_name = None, "chain-model"
    entry.cost = CostConfig(
        input=rates[0],
        output=rates[1],
        cache_read_input_token_cost=rates[2],
        cache_creation_input_token_cost=rates[3],
        cache_creation_input_token_cost_above_1hr=rates[4],
    )
    module = "codemie.service.analytics.handlers.coding_agent_pricing"
    with patch(f"{module}.llm_service.get_all_llm_model_info", return_value=[entry]):
        pricer = CatalogPricer()
        cost, missing = pricer.price_flagged("chain-model", TokenCounts(**counts))
        some = pricer.prices_some_usage("chain-model", TokenCounts(**counts))
    status = "unpriced" if missing and not some else "partial" if missing else "priced"
    return Decimal(repr(cost)).quantize(Decimal("1e-9")), status


async def _sql_price(rates: tuple[float | None, ...], counts: dict[str, int]) -> tuple[Decimal | None, str]:
    row = await _sql_row(rates, counts)
    return row["cost"], row["status"]


async def _sql_row(rates: tuple[float | None, ...], counts: dict[str, int]) -> dict:
    from codemie.repository.cli_analytics.ports import ModelRates
    from codemie.repository.cli_analytics.postgres import session_rates
    from tests.codemie.repository.cli_analytics.support.live_engine import get_live_engine

    exprs = priced_row_exprs("g", "g.model_name")
    params = {
        **cost_key_sql.rates_params([ModelRates("chain-model", *rates)]),
        **session_rates.meta_params(False),
    }
    names = ["rate_models", *(f"rate_{c}" for c in RATE_COLUMNS), "price_meta_enabled", "meta_rate_ratio"]
    sql = (
        f"SELECT {exprs.cost} AS cost, {exprs.status} AS status, {exprs.cache_read} AS cache_read FROM (VALUES ('chain-session', 'chain-model', "  # noqa: S608 - code constants
        "$9::bigint, $10::bigint, $11::bigint, $12::bigint, $13::bigint, $14::bigint)) "
        f"AS g(session_id, model_name, {', '.join(PRICE_COLUMNS)}) {exprs.rates_join}"
    )
    for name in sorted(names, key=len, reverse=True):
        sql = sql.replace(f"${name}", f"${names.index(name) + 1}")
    tokens = [
        counts.get(k, 0 if k not in ("cache_5m", "cache_1h") else None)
        for k in ("input", "output", "cache_read", "cache_creation", "cache_5m", "cache_1h")
    ]
    engine = await get_live_engine()
    try:
        async with engine.acquire() as conn:
            row = await conn.fetchrow(sql, *(params[n] for n in names), *tokens)
    finally:
        await engine.close()
    return dict(row)


@pytest.mark.asyncio
@pytest.mark.parametrize(("rates", "counts"), _CHAIN_CASES)
async def test_python_and_sql_price_a_missing_rate_through_the_same_chain(
    rates: tuple[float | None, ...], counts: dict[str, int]
) -> None:
    py_cost, py_status = _python_price(rates, counts)
    sql_cost, sql_status = await _sql_price(rates, counts)

    assert py_status == sql_status == "partial"
    assert sql_cost == py_cost
    assert py_cost > 0


@pytest.mark.asyncio
async def test_1000_1h_tokens_without_a_1h_rate_cost_the_cache_write_rate_on_both_paths() -> None:
    counts = {"cache_creation": 1_000, "cache_1h": 1_000}

    assert _python_price(_NO_1H_RATES, counts) == (Decimal("0.001250000"), "partial")
    assert await _sql_price(_NO_1H_RATES, counts) == (Decimal("0.001250000"), "partial")


@pytest.mark.asyncio
async def test_reads_without_a_cache_read_rate_cost_the_input_rate_on_both_paths() -> None:
    counts = {"cache_read": 1_000}

    assert _python_price(_NO_CACHE_RATES, counts) == (Decimal("0.003000000"), "partial")
    assert await _sql_price(_NO_CACHE_RATES, counts) == (Decimal("0.003000000"), "partial")


@pytest.mark.asyncio
async def test_a_model_without_rates_stays_unpriced_with_a_null_cost() -> None:
    # `model_rates_for` hands SQL all-NULL rates for an unusable entry, so no fallback can price its tokens
    assert await _sql_price((None,) * 5, {"cache_read": 1_000, "cache_creation": 10, "cache_1h": 10}) == (
        None,
        "unpriced",
    )


@pytest.mark.asyncio
async def test_the_cache_read_cost_is_null_for_an_unpriced_row_and_the_read_term_otherwise() -> None:
    # EPMCDME-18941: no rates at all: the cost and the cache-read cost are both NULL, never 0
    unpriced = await _sql_row((None,) * 5, {"cache_read": 1_000, "input": 10})
    assert (unpriced["cost"], unpriced["cache_read"], unpriced["status"]) == (None, None, "unpriced")
    # own cache-read rate: 1000 reads at 0.10e-6
    own = await _sql_row(_NO_1H_RATES, {"input": 7, "cache_read": 1_000})
    assert own["cache_read"] == Decimal("0.000100000") and own["status"] == "priced"
    # no cache-read rate: the chain prices the reads at input, as the cost does
    chained = await _sql_row(_NO_CACHE_RATES, {"input": 3, "cache_read": 1_000})
    assert chained["cache_read"] == Decimal("0.003000000") and chained["status"] == "partial"
    assert chained["cost"] == Decimal("0.003009000")
