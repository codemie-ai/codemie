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

"""The stored cost of one token row (EPMCDME-17196, Stage B): the SQL fragments that price a group row of
`session_model_groups` and a day row of `session_usage` with the same terms as the cost key.

`cost_key_sql.cost_terms` stays the one definition of the per-kind terms; this module only wraps its output in the
status rule (`priced` / `partial` / `unpriced`) and the rounding. A used kind is one with tokens > 0; a kind without
its own rate is priced through the shared rate chain (`cost_key_sql.chained_rate`). `unpriced`: some used kind has no
own rate and no used kind has a rate even through the chain (cost NULL, never 0); `partial`: some used kind has no own
rate but some usage is priced (a fallback rate, or another kind's rate); otherwise `priced`, a row with no tokens
included (cost 0). The cost is rounded to 9 decimals.
"""

from __future__ import annotations

import re
from typing import NamedTuple

from codemie.repository.cli_analytics.postgres.kind_masks import RATE_COLUMNS
from codemie.repository.cli_analytics.postgres.cost_key_sql import (
    cache_read_term,
    cost_terms,
    priced_test,
    unpriced_test,
)
from codemie.repository.cli_analytics.postgres.session_rates import ENABLED_PARAM, RATIO_PARAM, effective_rates_join

# The six token columns that enter the price: a change of any of them re-prices a stored row, a change of any other
# column (api_calls, thinking_tokens, web_*, durations, ttft_ms_sum, attrs, source_cost_usd) does not.
PRICE_TOKEN_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_creation_tokens",
    "cache_creation_5m_tokens",
    "cache_creation_1h_tokens",
)


class PricedExprs(NamedTuple):
    cost: str  # numeric, NULL when unpriced
    status: str  # 'priced' | 'partial' | 'unpriced'
    rates_join: str  # the effective rates join (`session_rates`) keyed on the row's own model name
    cache_read: str  # numeric, the cache-read part of `cost` at the same rates; NULL when unpriced (EPMCDME-18941)


# The largest value of `priced_cost_usd numeric(20, 9)`. A cost above it (a mis-scaled catalog rate times a huge token
# sum) would raise "numeric field overflow" and fail the whole sort-key statement of the batch, so it is capped.
COST_MAX = "99999999999.999999999"


def _clamped(cost: str) -> str:
    """`cost` capped at `COST_MAX`; a NULL stays NULL (a bare LEAST would turn it into the cap, as it ignores NULLs:
    -1 stands in for NULL, as no cost is negative)."""
    return f"nullif(least(coalesce({cost}, -1), {COST_MAX}::numeric), -1)"


def _relation(text: str, rel: str) -> str:
    return text if rel == "g" else re.sub(r"\bg\.", f"{rel}.", text)


def priced_row_exprs(rel: str, name_col: str, session_alias: str | None = None) -> PricedExprs:
    """Cost, status and cache-read cost of the token row `rel` (columns of a token group), rates joined on
    `name_col`: the session's price meta for the models it lists, else the catalog
    (`session_rates.effective_rates_join`). `session_alias` is the statement's `session_dims` row of `rel`'s session,
    placed before `rates_join`; without it `rates_join` joins it on `rel.session_id`.
    Needs the rate alias `r` of `rates_join`."""
    unpriced, priced = _relation(unpriced_test(), rel), _relation(priced_test(), rel)
    terms = _relation(cost_terms(), rel)
    rounded = f"round(({terms})::numeric, 9)"
    cost = f"CASE WHEN {unpriced} AND NOT {priced} THEN NULL ELSE {_clamped(rounded)} END"
    status = f"CASE WHEN {unpriced} AND NOT {priced} THEN 'unpriced' WHEN {unpriced} THEN 'partial' ELSE 'priced' END"
    # One term of `cost` at the same rates (EPMCDME-18941), capped like it: above the cap the term alone overflows
    # `priced_cache_read_cost_usd numeric(20, 9)` and would fail the batch the cap protects.
    read = _relation(cache_read_term(), rel)
    cache_read = f"CASE WHEN {unpriced} AND NOT {priced} THEN NULL ELSE {_clamped(f'round(({read})::numeric, 9)')} END"
    if session_alias is None:
        join = effective_rates_join(session_alias="pmd", model_expr=name_col, session_id_expr=f"{rel}.session_id")
    else:
        join = effective_rates_join(session_alias=session_alias, model_expr=name_col)
    return PricedExprs(cost, status, join, cache_read)


def day_row_as_group(alias: str) -> str:
    """Select list that shapes a `session_usage` row `alias` as a token group: NULL token counts become 0 and a NULL
    model the empty name, so `priced_row_exprs` reads it unchanged."""
    columns = ", ".join(f"coalesce({alias}.{c}, 0) AS {c}" for c in PRICE_TOKEN_COLUMNS)
    return f"coalesce({alias}.model, '') AS model_name, {columns}"


# The day pass of the refresher (EPMCDME-17196, Stage B). The names are `rollups._KEYS` and `rollups._USAGE`
# (a text test pins the equality; rollups imports this module, so it cannot be imported back here).
_KEYS_TABLE = "_cli_rollup_keys"
_USAGE_BIT = 16
# The primary key of `session_usage` (migration a1c1a0000006), the one list the day pass and the rebuild's carry-over
# join (`rollups`) both read; a test pins it to the migration's key and NOT NULL columns.
SESSION_USAGE_KEY_COLUMNS = (
    "session_id",
    "day",
    "model",
    "speed",
    "inference_geo",
    "scope_kind",
    "scope_name",
    "agent_id",
)

# The raw model names (the empty name for NULL) of the rewritten day rows of `$1` sessions, whose rates the pass needs.
DAY_MODEL_NAMES_SQL = (
    "SELECT DISTINCT coalesce(u.model, '') AS model_name FROM session_usage u "  # noqa: S608 - code constants and trusted fragments; values are bound parameters
    f"JOIN {_KEYS_TABLE} k ON k.session_id = u.session_id AND k.day = u.day "
    f"WHERE k.kinds & {_USAGE_BIT} <> 0 AND u.session_id = ANY($1::text[])"
)


# The bind parameters of the day pass, in order: the rate arrays as `cost_key_sql.rates_params` builds them, then
# `session_rates.meta_params`.
DAY_PRICING_PARAMS = ("rate_models", *(f"rate_{c}" for c in RATE_COLUMNS), ENABLED_PARAM[1:], RATIO_PARAM[1:])


def _group_row_exprs() -> PricedExprs:
    """The priced expressions of a token group under the alias `g`, keyed on its own model name."""
    return priced_row_exprs("g", "g.model_name")


def _same_usage_row(rel: str) -> str:
    """The condition that `rel` is the `session_usage` row `u`, by its primary key."""
    return " AND ".join(f"u.{c} = {rel}.{c}" for c in SESSION_USAGE_KEY_COLUMNS)


def _day_pricing_sql() -> str:
    exprs = _group_row_exprs()
    keys = ", ".join(f"d.{c}" for c in SESSION_USAGE_KEY_COLUMNS)
    same_row = _same_usage_row("g")
    sql = (
        f"WITH priced AS (UPDATE session_usage u SET priced_cost_usd = {exprs.cost}, price_status = {exprs.status}, "  # noqa: S608 - code constants and trusted fragments; values are bound parameters
        f"priced_cache_read_cost_usd = {exprs.cache_read} "
        f"FROM (SELECT {keys}, {day_row_as_group('d')} FROM session_usage d "
        f"JOIN {_KEYS_TABLE} k ON k.session_id = d.session_id AND k.day = d.day "
        f"WHERE k.kinds & {_USAGE_BIT} <> 0 AND k.session_id <> '' AND d.price_status IS NULL) g "
        f"{exprs.rates_join} WHERE {same_row} RETURNING g.session_id, r.meta_bounded) "
        "SELECT count(*) FILTER (WHERE meta_bounded) AS bounded_rows, "
        "count(DISTINCT session_id) FILTER (WHERE meta_bounded) AS bounded_sessions FROM priced"
    )
    return _numbered(sql, DAY_PRICING_PARAMS)


def _numbered(sql: str, params: tuple[str, ...]) -> str:
    numbered = {name: number for number, name in enumerate(params, 1)}
    for name in sorted(numbered, key=len, reverse=True):  # `rate_cache_write` is a prefix of `rate_cache_write_1h`
        sql = sql.replace(f"${name}", f"${numbered[name]}")
    return sql


# Prices the rewritten day rows still without a status, with the bind parameters of `DAY_PRICING_PARAMS`: `$1`
# (models), `$2..$6` (the `RATE_COLUMNS` arrays), `$7` the price meta switch, `$8` the bound ratio. Returns one row:
# how many day rows (and of how many sessions) the price meta bound sent back to the catalog.
DAY_PRICING_SQL = _day_pricing_sql()


# The bind parameters of the price meta sweep's day pass: those of the day pass, then the sweep's session ids.
SESSION_DAY_PRICING_PARAMS = (*DAY_PRICING_PARAMS, "session_ids")


def _session_day_pricing_sql() -> str:
    exprs = _group_row_exprs()
    keys = ", ".join(f"d.{c}" for c in SESSION_USAGE_KEY_COLUMNS)
    picked = ", ".join(f"g.{c}" for c in SESSION_USAGE_KEY_COLUMNS)
    same_row = _same_usage_row("p")
    sql = (
        f"WITH p AS (SELECT {picked}, {exprs.cost} AS cost, {exprs.status} AS status, "  # noqa: S608 - code constants and trusted fragments; values are bound parameters
        f"{exprs.cache_read} AS cache_read, r.meta_bounded "
        f"FROM (SELECT {keys}, {day_row_as_group('d')} FROM session_usage d "
        "WHERE d.session_id = ANY($session_ids::text[])) g "
        f"{exprs.rates_join}), "
        "w AS (UPDATE session_usage u SET priced_cost_usd = p.cost, price_status = p.status, "
        "priced_cache_read_cost_usd = p.cache_read FROM p "
        f"WHERE {same_row} "
        "AND (u.priced_cost_usd IS DISTINCT FROM p.cost OR u.price_status IS DISTINCT FROM p.status "
        "OR u.priced_cache_read_cost_usd IS DISTINCT FROM p.cache_read)) "
        "SELECT p.session_id, count(*) FILTER (WHERE p.meta_bounded) AS bounded_rows FROM p "
        "GROUP BY p.session_id HAVING bool_or(p.meta_bounded)"
    )
    return _numbered(sql, SESSION_DAY_PRICING_PARAMS)


# The day pass of the price meta sweep (B4): re-prices every stored `session_usage` row of the `$9` sessions with the
# effective rates, whatever its status or day (the stored tokens; not limited to raw retention), rewriting a row only
# when its cost, status or cache-read cost changes. Returns, per session with any, how many of its rows the bound sent
# back to the catalog (`r.meta_bounded`).
SESSION_DAY_PRICING_SQL = _session_day_pricing_sql()


# The repair of stored `unpriced` rows (EPMCDME-18941, `unpriced_repair`): the rows of the `$session_ids` sessions that
# are `unpriced` and carry a model of `$repair_models` are priced at the effective rates, and rewritten only when that
# prices them (`priced` or `partial`). A row stored `priced` or `partial` is never touched: its cost stays frozen.
UNPRICED_REPAIR_PARAMS = (*DAY_PRICING_PARAMS, "session_ids", "repair_models")


def _unpriced_group_repair_sql() -> str:
    exprs = _group_row_exprs()
    sql = (
        f"WITH p AS (SELECT g.session_id, g.model_name, {exprs.cost} AS cost, {exprs.status} AS status, "  # noqa: S608 - code constants and trusted fragments; values are bound parameters
        f"{exprs.cache_read} AS cache_read FROM session_model_groups g {exprs.rates_join} "
        "WHERE g.session_id = ANY($session_ids::text[]) AND g.price_status = 'unpriced' "
        "AND g.model_name = ANY($repair_models::text[])) "
        "UPDATE session_model_groups m SET priced_cost_usd = p.cost, price_status = p.status, "
        "priced_cache_read_cost_usd = p.cache_read FROM p "
        "WHERE m.session_id = p.session_id AND m.model_name = p.model_name AND m.price_status = 'unpriced' "
        "AND p.status <> 'unpriced' RETURNING m.session_id"
    )
    return _numbered(sql, UNPRICED_REPAIR_PARAMS)


def _unpriced_day_repair_sql() -> str:
    exprs = _group_row_exprs()
    keys = ", ".join(f"d.{c}" for c in SESSION_USAGE_KEY_COLUMNS)
    picked = ", ".join(f"g.{c}" for c in SESSION_USAGE_KEY_COLUMNS)
    same_row = _same_usage_row("p")
    sql = (
        f"WITH p AS (SELECT {picked}, {exprs.cost} AS cost, {exprs.status} AS status, "  # noqa: S608 - code constants and trusted fragments; values are bound parameters
        f"{exprs.cache_read} AS cache_read "
        f"FROM (SELECT {keys}, {day_row_as_group('d')} FROM session_usage d "
        "WHERE d.session_id = ANY($session_ids::text[]) AND d.price_status = 'unpriced' "
        "AND coalesce(d.model, '') = ANY($repair_models::text[])) g "
        f"{exprs.rates_join}) "
        "UPDATE session_usage u SET priced_cost_usd = p.cost, price_status = p.status, "
        f"priced_cache_read_cost_usd = p.cache_read FROM p WHERE {same_row} AND u.price_status = 'unpriced' "
        "AND p.status <> 'unpriced' RETURNING u.session_id"
    )
    return _numbered(sql, UNPRICED_REPAIR_PARAMS)


UNPRICED_GROUP_REPAIR_SQL = _unpriced_group_repair_sql()
UNPRICED_DAY_REPAIR_SQL = _unpriced_day_repair_sql()  # both return the session of every row they rewrote

# The raw model names of the `unpriced` day rows of the `$1` sessions, whatever their day.
UNPRICED_DAY_MODEL_NAMES_SQL = (
    "SELECT DISTINCT coalesce(model, '') AS model_name FROM session_usage "
    "WHERE session_id = ANY($1::text[]) AND price_status = 'unpriced'"
)
