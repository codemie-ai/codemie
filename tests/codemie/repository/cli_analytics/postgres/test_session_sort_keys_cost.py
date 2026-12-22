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

"""The stored cost of the model groups, written by the sort-keys statement (EPMCDME-17196, Stage B). Text and
fake-connection tests: the statement itself runs in the live files."""

from __future__ import annotations

import pytest

from codemie.repository.cli_analytics.ports import ModelRates
from codemie.repository.cli_analytics.postgres import session_sort_keys
from codemie.repository.cli_analytics.postgres.cost_row_sql import PRICE_TOKEN_COLUMNS, priced_row_exprs
from codemie.repository.cli_analytics.postgres.session_sort_keys import SORT_KEYS_SQL


def _flat(text: str) -> str:
    return " ".join(text.split())


MG_UPSERT = _flat(SORT_KEYS_SQL.split("mg_upsert AS (", 1)[1].split("mg_delete AS (", 1)[0])
MG_DELETE = _flat(SORT_KEYS_SQL.split("mg_delete AS (", 1)[1])
CONFLICT_WHERE = MG_UPSERT.split(" WHERE m.", 1)[1]
# The price meta sweep's sessions (`$14`, B4) are re-priced even with unchanged tokens; every other writer binds none.
REPRICED = "m.session_id = ANY($14::text[])"
CONFLICT_WHERE_UNLESS_REPRICED = CONFLICT_WHERE.split(f" OR ({REPRICED}", 1)[0]
SET_CLAUSE = MG_UPSERT.split("DO UPDATE SET", 1)[1].split(" WHERE m.", 1)[0]


def test_the_upsert_writes_the_cost_columns_and_the_delete_does_not() -> None:
    assert "INSERT INTO session_model_groups" in MG_UPSERT and "IS DISTINCT FROM" in MG_UPSERT
    for name in ("priced_cost_usd", "price_status", "priced_cache_read_cost_usd"):
        assert name in MG_UPSERT
        assert name not in MG_DELETE
    exprs = priced_row_exprs("g", "g.model_name", session_alias="d")
    assert _flat(exprs.cost) in MG_UPSERT and _flat(exprs.status) in MG_UPSERT
    # the cache-read cost is stored next to the cost (EPMCDME-18941)
    assert "has_cost_daily, priced_cost_usd, price_status, priced_cache_read_cost_usd)" in MG_UPSERT
    assert f"CASE WHEN $11::boolean THEN {_flat(exprs.cache_read)} END FROM g" in MG_UPSERT
    # the effective rates read the meta of the group's own `session_dims` row `d`, joined before them
    join = _flat(session_sort_keys._numbered(exprs.rates_join))
    assert join in MG_UPSERT
    assert MG_UPSERT.index("JOIN session_dims d ON") < MG_UPSERT.index(join)
    assert "d.price_meta -> 'models'" in MG_UPSERT and "price_meta" not in MG_DELETE


def test_a_rate_change_alone_never_rewrites_a_group() -> None:
    for name in ("priced_cost_usd", "price_status", "priced_cache_read_cost_usd", "$11"):
        assert name not in CONFLICT_WHERE_UNLESS_REPRICED
    # only the sweep's own sessions are rewritten for a changed cost; the cache-read cost is stored next to the cost
    # (EPMCDME-18941), so a change of it alone rewrites a re-priced group too
    assert CONFLICT_WHERE.endswith(
        f"OR ({REPRICED} AND (m.priced_cost_usd IS DISTINCT FROM EXCLUDED.priced_cost_usd "
        "OR m.price_status IS DISTINCT FROM EXCLUDED.price_status "
        "OR m.priced_cache_read_cost_usd IS DISTINCT FROM EXCLUDED.priced_cache_read_cost_usd)) ),"
    )


def test_the_set_clause_keeps_the_cost_unless_a_price_token_changed() -> None:
    for name in ("priced_cost_usd", "price_status", "priced_cache_read_cost_usd"):
        assert f"{name} = CASE WHEN" in SET_CLAUSE
        assert f"THEN (CASE WHEN $11::boolean THEN EXCLUDED.{name} ELSE NULL END) ELSE m.{name} END" in SET_CLAUSE
    for column in PRICE_TOKEN_COLUMNS:
        assert f"m.{column} IS DISTINCT FROM EXCLUDED.{column}" in SET_CLAUSE
    assert "has_cost_daily" not in SET_CLAUSE.split("CASE WHEN", 2)[1]


def test_the_flag_is_the_eleventh_argument_after_the_rate_arrays_and_the_meta_params_follow() -> None:
    assert session_sort_keys._RATE_ARGS["rate_models"] == "$5"
    assert session_sort_keys._RATE_ARGS["rate_cache_write_1h"] == "$10"
    assert session_sort_keys._RATE_ARGS["price_meta_enabled"] == "$12"
    assert session_sort_keys._RATE_ARGS["meta_rate_ratio"] == "$13"
    assert "$11" in SORT_KEYS_SQL and "$12::boolean" in SORT_KEYS_SQL and "$13::float8" in SORT_KEYS_SQL
    assert "$14::text[]" in SORT_KEYS_SQL and "$16" not in SORT_KEYS_SQL and "$price_meta_enabled" not in SORT_KEYS_SQL
    # the cost key joins its own list of models ($15), the priced groups the whole one ($5) (EPMCDME-18941)
    key, groups = SORT_KEYS_SQL.split("ck AS (", 1)[1].split("mu AS (", 1)[0], MG_UPSERT
    assert "unnest($15::text[]" in key and "unnest($5::text[]" not in key
    assert "unnest($5::text[]" in groups and "$15" not in groups
    assert "$4::text" in SORT_KEYS_SQL


class _Conn:
    def __init__(self, enabled: bool = False) -> None:
        self.args: tuple = ()
        self.enabled = enabled
        self.switch_reads = 0

    async def execute(self, sql, *args, timeout=None):
        self.args = args
        return "UPDATE 0"

    async def fetchval(self, sql, timeout=None):
        assert "price_meta_enabled" in sql
        self.switch_reads += 1
        return self.enabled


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, False, True])
async def test_price_now_defaults_to_false_and_is_bound_after_the_rates(flag) -> None:
    conn = _Conn()
    kwargs = {} if flag is None else {"price_now": flag}

    await session_sort_keys.update_session_sort_keys(
        conn,  # type: ignore[arg-type]
        ["s1"],
        {},
        {"m": ModelRates(model="m"), "new": ModelRates(model="new", input=1.0, fetched=True)},
        "v1",
        **kwargs,
    )

    assert conn.args[3] == "v1"
    assert len(conn.args) == 15
    assert conn.args[10] is bool(flag)
    assert conn.args[11:13] == (False, 10.0) and conn.switch_reads == 1  # the switch, read when not handed in
    assert conn.args[13] == []  # no session re-priced whatever its tokens (only the price meta sweep binds them)
    assert conn.args[4] == ["m", "new"] and conn.args[14] == ["m", None]  # a fetched rate never prices the cost key


@pytest.mark.asyncio
async def test_a_switch_handed_in_is_bound_without_a_read() -> None:
    conn = _Conn(enabled=False)

    await session_sort_keys.update_session_sort_keys(
        conn,  # type: ignore[arg-type]
        ["s1"],
        {},
        {"m": ModelRates(model="m")},
        "v1",
        meta_enabled=True,
    )

    assert conn.args[11] is True and conn.switch_reads == 0


def test_the_freeze_guard_is_token_only_and_covers_exactly_the_six_price_columns() -> None:
    guard = SET_CLAUSE.split("CASE WHEN ", 2)[1].split(" THEN ", 1)[0].removesuffix(f" OR {REPRICED}")

    assert guard.count("IS DISTINCT FROM") == 6 == len(PRICE_TOKEN_COLUMNS)
    for other in ("model_name", "has_cost_daily", "normalized_model_name", "api_call", "thinking_tokens"):
        assert other not in guard
    assert guard.count(" OR ") == 5


def test_the_flag_only_decides_what_a_changed_group_takes_never_whether_an_unchanged_one_is_kept() -> None:
    for name in ("priced_cost_usd", "price_status", "priced_cache_read_cost_usd"):
        assert f"ELSE m.{name} END" in SET_CLAUSE  # unchanged tokens: the old value, flag or not
        assert f"ELSE NULL END) ELSE m.{name}" in SET_CLAUSE  # changed, no flag: NULL
