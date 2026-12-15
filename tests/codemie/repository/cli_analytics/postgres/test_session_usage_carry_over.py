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

"""The day-row cost carry-over of the `session_usage` rebuild (EPMCDME-17196, Stage B): text tests of the statements.
The behaviour is proved by the live files."""

from __future__ import annotations

import hashlib
import re

from codemie.repository.cli_analytics.postgres import rollups
from codemie.repository.cli_analytics.postgres.cost_row_sql import PRICE_TOKEN_COLUMNS

KEY_COLUMNS = ("session_id", "day", "model", "speed", "inference_geo", "scope_kind", "scope_name", "agent_id")
OLD = rollups._USAGE_OLD
COPY, STALE_DELETE, DELETE, INSERT = (" ".join(s.split()) for s in rollups._SESSION_USAGE)


def test_the_copy_runs_before_both_deletes_and_only_for_usage_keys() -> None:
    statements = rollups._SESSION_USAGE

    assert len(statements) == 4
    assert statements[0].lstrip().startswith(f"INSERT INTO {OLD} ")
    assert statements[1].lstrip().startswith("DELETE FROM session_usage")  # the stale totals rows
    assert statements[2].lstrip().startswith("DELETE FROM session_usage")  # the key days
    assert statements[3].lstrip().startswith("INSERT INTO session_usage ")
    assert {int(g) for g in re.findall(r"kinds & (\d+)", COPY)} == {rollups._USAGE}
    assert "FROM session_usage u" in COPY


def test_the_copy_covers_the_key_days_and_the_subagent_totals_rows_of_those_sessions() -> None:
    assert "k.day = u.day" in COPY
    assert "u.attrs->>'token_source' = 'subagent_usage'" in COPY
    # the cache-read cost is stored next to the cost (EPMCDME-18941), so it is carried over with it
    for column in (*KEY_COLUMNS, *PRICE_TOKEN_COLUMNS, "priced_cost_usd", "price_status", "priced_cache_read_cost_usd"):
        assert f"u.{column}" in COPY


def test_the_temp_table_holds_the_key_the_price_tokens_and_the_cost() -> None:
    create = " ".join(rollups._CREATE_USAGE_OLD.split())

    assert create.startswith(f"CREATE TEMP TABLE IF NOT EXISTS {OLD} (")
    assert create.endswith("ON COMMIT DELETE ROWS")
    for column in (*KEY_COLUMNS, *PRICE_TOKEN_COLUMNS, "priced_cost_usd", "price_status", "priced_cache_read_cost_usd"):
        assert f"{column} " in create
    assert "priced_cache_read_cost_usd numeric(20, 9)" in create
    assert "api_calls" not in create and "thinking_tokens" not in create and "attrs" not in create


def test_the_insert_writes_the_cost_columns_from_a_subquery_joined_to_the_old_rows() -> None:
    # the cache-read cost is stored next to the cost (EPMCDME-18941)
    assert re.search(
        r"\(session_id, day, .*, attrs, priced_cost_usd, price_status, priced_cache_read_cost_usd\) SELECT", INSERT
    )
    assert re.search(
        rf"FROM \( SELECT x\.session_id, x\.day.* \) a \(session_id, day, .* attrs\) LEFT JOIN {OLD} o ON", INSERT
    )
    assert "o.priced_cost_usd, o.price_status, o.priced_cache_read_cost_usd" in INSERT
    join = INSERT.split(f"LEFT JOIN {OLD} o ON", 1)[1]
    for column in KEY_COLUMNS:
        assert f"o.{column} = a.{column}" in join
    for column in PRICE_TOKEN_COLUMNS:
        assert f"o.{column} IS NOT DISTINCT FROM a.{column}" in join
    for column in KEY_COLUMNS:
        assert f"o.{column} IS NOT DISTINCT FROM" not in join  # key columns are NOT NULL: plain equality


def test_a_change_outside_the_price_tokens_keeps_the_old_cost() -> None:
    assert PRICE_TOKEN_COLUMNS == (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "cache_creation_5m_tokens",
        "cache_creation_1h_tokens",
    )
    join = INSERT.split(f"LEFT JOIN {OLD} o ON", 1)[1]
    for column in ("api_calls", "thinking_tokens", "web_search_requests", "web_fetch_requests", "api_duration_ms"):
        assert f"o.{column}" not in join
    for column in ("ttft_ms_sum", "attrs", "source_cost_usd"):
        assert f"o.{column}" not in join


def test_the_recompute_statements_take_no_parameters() -> None:
    for statement in rollups.RECOMPUTE:
        assert not re.search(r"\$\d", statement), statement[:80]
    assert isinstance(rollups.RECOMPUTE, list)
    assert OLD in rollups._TRIGGER_BITS and rollups._TRIGGER_BITS[OLD] == rollups._USAGE


def test_the_other_daily_tables_are_built_by_the_unchanged_replace_daily() -> None:
    assert rollups._replace_daily("x", 4, "(a) SELECT 1") == [
        "DELETE FROM x t USING _cli_rollup_keys k WHERE k.kinds & 4 <> 0 AND t.day = k.day AND "
        "t.session_id = k.session_id",
        "INSERT INTO x (a) SELECT 1",
    ]
    others = [
        statement
        for statement in rollups.RECOMPUTE
        if re.match(r"\s*(?:INSERT INTO|DELETE FROM|UPDATE)\s+(\w+)", statement).group(1) not in ("session_usage", OLD)
    ]
    assert len(others) == 22
    joined = "\n".join(others)
    assert hashlib.sha256(joined.encode()).hexdigest() == _OTHER_STATEMENTS_DIGEST


# sha256 of every RECOMPUTE statement except the session_usage ones, as they were before the carry-over, plus the one
# line the review fix CR-006 added to the session_dims `price_meta` branch (`AND octet_length(e.value::text) <= 32768`)
# and the `price_meta_key` column of the session_dims statement (EPMCDME-17196, the version of the stored prices):
# without the key the digest is ec1ffbf60856f274721c956ce9aa88c4e6083087530b8199c48eaa23379201d4, the earlier pin.
# The key now hashes the whole price meta (a meta without `models` hashes like `models: {}`, review comment on the
# price meta key), so the pin moved from 93d9d3478b49e4bc20b6868d49b6fa70f62f93bbcd1f82cf7bbe664d89371ac5.
_OTHER_STATEMENTS_DIGEST = "a91e6bc3f6fdb21ff8c551a5bc9f814d3092616d9fb2b21869985cbe3ad9b76d"


def test_the_join_compares_eight_key_columns_and_exactly_the_six_price_tokens() -> None:
    join = INSERT.split(f"LEFT JOIN {OLD} o ON", 1)[1]

    assert len(PRICE_TOKEN_COLUMNS) == 6
    assert join.count("IS NOT DISTINCT FROM") == 6
    assert len(re.findall(r"o\.\w+ = a\.\w+", join)) == len(KEY_COLUMNS) == 8


def test_the_old_rows_are_copied_before_any_delete_and_restored_by_the_one_insert() -> None:
    texts = [" ".join(s.split()) for s in rollups._SESSION_USAGE]
    copy, insert = texts[0], texts[3]

    assert copy.startswith(f"INSERT INTO {OLD}") and insert.startswith("INSERT INTO session_usage")
    assert all(s.startswith("DELETE FROM session_usage") for s in texts[1:3])
    assert "priced_cost_usd" in copy and "priced_cost_usd" in insert
