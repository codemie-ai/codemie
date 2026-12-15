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

"""Text-level checks of the stored cost read in `priced_groups_cte(stored=True)` (no Postgres)."""

from __future__ import annotations

import re

from codemie.repository.cli_analytics.postgres.cost_key_sql import cost_terms, unpriced_test
from codemie.repository.cli_analytics.postgres.grouped_cost_sql import priced_groups_cte

_STORED_TEST = "g.price_status IN ('priced','partial') AND g.priced_cost_usd IS NOT NULL"


def test_stored_form_selects_the_stored_cost_with_the_live_term_in_else():
    sql = priced_groups_cte(stored=True)
    assert "m.priced_cost_usd, m.price_status" in sql
    assert "NULL::numeric AS priced_cost_usd, NULL::text AS price_status" in sql
    live_cost = f"round(({cost_terms()})::numeric, 9)"
    assert f"CASE WHEN {_STORED_TEST} THEN g.priced_cost_usd ELSE {live_cost} END" in sql


def test_stored_flags_follow_the_same_split():
    sql = priced_groups_cte(stored=True)
    assert f"CASE WHEN {_STORED_TEST} THEN g.price_status = 'partial' ELSE {unpriced_test()} END" in sql
    has_rate = re.search(r"CASE WHEN " + re.escape(_STORED_TEST) + r" THEN \(g\.input_tokens > 0 OR .*? ELSE", sql)
    assert has_rate, "has_rate of a stored row is 'the group has used tokens'"


def test_all_live_form_never_mentions_the_stored_columns():
    sql = priced_groups_cte()
    assert "price_status" not in sql and "priced_cost_usd" not in sql


def test_priced_q_replace_still_finds_the_live_text():
    live = priced_groups_cte()
    assert live in f"WITH sel AS (SELECT 1), {live} SELECT 1"
    assert live != priced_groups_cte(stored=True)


def test_stored_cache_read_cost_reads_the_stored_column_and_caps_the_live_term_of_a_legacy_row():
    """CR-003, then EPMCDME-18941: a stored row with a stored cache-read reads it as it is; a legacy stored row
    (stored cache-read NULL) keeps the live cache-read capped at its frozen cost, like `price_session_models`.
    The pin changed with EPMCDME-18941: the stored cache-read column comes first in the CASE."""
    from codemie.repository.cli_analytics.postgres.cost_key_sql import cache_read_term

    sql = priced_groups_cte(stored=True)
    live = f"round(({cache_read_term()})::numeric, 9)"
    assert (
        f"CASE WHEN {_STORED_TEST} AND g.priced_cache_read_cost_usd IS NOT NULL THEN g.priced_cache_read_cost_usd "
        f"WHEN {_STORED_TEST} THEN LEAST({live}, g.priced_cost_usd) ELSE {live} END"
    ) in sql
    assert "LEAST(" not in priced_groups_cte()


def test_both_arms_of_the_stored_form_carry_the_stored_cache_read_column():
    """EPMCDME-18941: the stored arm reads the column, the live arm (sessions of `live`) has none."""
    sql = " ".join(priced_groups_cte(stored=True).split())
    assert "m.priced_cost_usd, m.price_status, m.priced_cache_read_cost_usd" in sql
    assert "NULL::text AS price_status, NULL::numeric AS priced_cache_read_cost_usd" in sql
    assert "priced_cache_read_cost_usd" not in priced_groups_cte()


def test_before_the_cache_read_migration_the_stored_reads_select_null_for_the_column():
    # EPMCDME-18941: a request can come before migration a1c1a0000024 has added the column; the stored reads then
    # select NULL in its place (every stored row reads as a legacy one) and keep the column names the outer SQL reads
    from codemie.repository.cli_analytics.postgres.cost_key_sql import STORED_COST_COLUMNS, STORED_COST_SOURCE
    from codemie.repository.cli_analytics.postgres.stored_mode import without_stored_cache_read

    stored = without_stored_cache_read(priced_groups_cte(stored=True))
    assert "m.priced_cache_read_cost_usd" not in stored
    assert "NULL::numeric AS priced_cache_read_cost_usd\n                FROM session_model_groups m" in stored
    assert "g.priced_cache_read_cost_usd IS NOT NULL" in stored  # the outer rule reads the (NULL) arm column
    source = without_stored_cache_read(STORED_COST_SOURCE)
    assert "sm.priced_cache_read_cost_usd" not in source
    assert "NULL::numeric AS priced_cache_read_cost_usd" in source
    columns = without_stored_cache_read(STORED_COST_COLUMNS)
    assert columns.endswith("NULL::numeric AS stored_cache_read_cost_usd")
    assert without_stored_cache_read(", m.priced_cost_usd, m.price_status, m.priced_cache_read_cost_usd") == (
        ", m.priced_cost_usd, m.price_status, NULL::numeric"
    )
