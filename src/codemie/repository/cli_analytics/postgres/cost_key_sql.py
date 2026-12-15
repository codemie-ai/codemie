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

"""SQL builders of the per-session cost key and the priced-kind flags of the CLI Analytics Sessions list.

The token grouping (one row per session and raw model), the cost key that the `cost_usd` sort orders by (the SQL twin
of `CatalogPricer.price`) and the kind flags that decide which price columns the response shows all read the same
groups and the same kind-to-rate table, so they live together. The reader composes them into its statements; every
builder here needs the CTE `sel` (the selected sessions) of the statement it is placed in.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from codemie.repository.cli_analytics.ports import RATE_FALLBACKS, ModelRates
from codemie.repository.cli_analytics.postgres.kind_masks import KIND_BITS, KIND_TOKENS, RATE_COLUMNS
from codemie.repository.cli_analytics.postgres.session_rates import effective_rates_join, meta_params


def normalized_model_name(column: str) -> str:
    """First drop a trailing Bedrock version '-v1' with no colon that follows 'anthropic.claude-…' (a Bedrock id,
    case-insensitive), e.g. 'bedrock/eu.anthropic.claude-opus-4-6-v1' -> '…anthropic.claude-opus-4-6'; the colon form
    '-v1:0' keeps the date-stamp rule below. Then strip a LiteLLM route prefix ('bedrock/[<region>.]anthropic.',
    'vertex_ai/', 'anthropic/anthropic.', 'anthropic/', case-insensitive), then an optional leading LiteLLM Bedrock
    provider wrapper ('bedrock/'), a routing prefix ('converse/' or 'invoke/'), an optional region token plus
    'anthropic.' provider prefix (e.g. 'us.anthropic.', 'us-gov-west-1.anthropic.', 'anthropic.'), and a trailing
    Bedrock inference-profile version tag ('-v1:0'-style) when it immediately follows an
    8-digit date stamp, e.g. '-20251001-v1:0'. Last, Vertex's '@YYYYMMDD' becomes '-YYYYMMDD'
    (e.g. 'vertex_ai/claude-haiku-4-5@20251001' -> 'claude-haiku-4-5-20251001').
    LiteLLM's own Bedrock provider convention nests an API-path marker behind the
    'bedrock/' provider prefix (e.g. 'bedrock/converse/...'); not yet observed in this
    telemetry source, but a documented real pattern, so the wrapper is stripped defensively.
    The routing-prefix and provider-prefix strips are case-insensitive (a routing
    layer that emits a different case for these tokens must still normalize the same way).
    Never touches a date stamp on its own, a model's own version dash inside the id,
    or a trailing '-v\\d+:\\d+' shape that is not preceded by that date stamp.
    Dotted Claude versions are dashed last ('claude-sonnet-4.6' -> 'claude-sonnet-4-6', the form the catalog
    prices), case-insensitively, exactly as `normalize_model` does, so a dotted and a dashed spelling of one
    model are one group.
    """
    without_bedrock_version = f"regexp_replace({column}, '(anthropic\\.claude-[a-z0-9.-]*?)-v1$', '\\1', 'i')"
    without_route_prefix = (
        f"regexp_replace({without_bedrock_version}, "
        "'^(bedrock/([a-z0-9-]+\\.)?anthropic\\.|vertex_ai/|anthropic/(anthropic\\.)?)', '', 'i')"
    )
    without_routing_prefix = f"regexp_replace({without_route_prefix}, '^(bedrock/)?(converse|invoke)/', '', 'i')"
    without_prefix = f"regexp_replace({without_routing_prefix}, '^([a-z0-9-]+\\.)?anthropic\\.', '', 'i')"
    without_version_tag = f"regexp_replace({without_prefix}, '(\\d{{8}})-v\\d+:\\d+$', '\\1')"
    without_vertex_date = f"regexp_replace({without_version_tag}, '@(\\d{{8}})$', '-\\1')"
    return (
        f"CASE WHEN {without_vertex_date} ~* '^claude-' "
        f"THEN regexp_replace({without_vertex_date}, '(?<=\\d)\\.(?=\\d)', '-', 'g') ELSE {without_vertex_date} END"
    )


_SEL_SESSIONS = ("c.session_id IN (SELECT session_id FROM sel)", "u.session_id IN (SELECT session_id FROM sel)")


def _sessions_of(live: bool) -> tuple[str, str]:
    """The session conditions of the two token sources: `sel`, or with `live` only the CTE `live` (the sessions of a
    stored read whose values are computed by today's statement). `live` selects from `sel`, so it is the same scope;
    adding `sel` would make the planner hash the whole window and read every token row to find a handful."""
    if not live:
        return _SEL_SESSIONS
    return (
        "c.session_id IN (SELECT session_id FROM live)",
        "u.session_id IN (SELECT session_id FROM live)",
    )


def _token_rows(session_where: str, usage_where: str) -> str:
    """Token rows of the selected sessions: `cost_daily` plus the subagent totals-only rows of `session_usage`
    (attrs.token_source = 'subagent_usage'), which are priced at query time. The writer guarantees a totals row
    exists only when no request of that agent is kept, so nothing is counted twice. The 5m / 1h sums stay
    NULL when no row carries a split; only the four base counts are coalesced.

    Date, user, project, repository and branch filters need no copy here: both branches are scoped by
    `session_id IN (SELECT session_id FROM sel)`, and `sel` (see `_sessions_cte`) is where the window and
    every filter are decided."""
    return (
        "(SELECT t.session_id, t.model_name, t.input_tokens, t.output_tokens, t.cache_read_tokens,"
        " t.cache_creation_tokens, t.cache_creation_5m_tokens, t.cache_creation_1h_tokens FROM ("
        "SELECT c.session_id, c.model_name, c.input_tokens, c.output_tokens, c.cache_read_tokens,"
        " c.cache_creation_tokens, c.cache_creation_5m_tokens, c.cache_creation_1h_tokens"
        f" FROM cost_daily c WHERE {session_where}"
        " UNION ALL "
        "SELECT u.session_id, coalesce(u.model, ''), coalesce(u.input_tokens, 0), coalesce(u.output_tokens, 0),"
        " coalesce(u.cache_read_tokens, 0), coalesce(u.cache_creation_tokens, 0),"
        " u.cache_creation_5m_tokens, u.cache_creation_1h_tokens"
        f" FROM session_usage u WHERE u.attrs->>'token_source' = 'subagent_usage' AND {usage_where}"
        ") t) c"
    )


def model_token_groups(normalized: bool = True, live: bool = False) -> str:
    """THE token grouping: one row per (session, raw model) of the selected sessions, summed from `cost_daily` and
    the subagent totals-only rows of `session_usage` (see _token_rows), scoped by `sel`. Columns: session_id,
    model_name, normalized_model_name and the six token sums (the 5m / 1h sums stay NULL when no row has a split).
    `get_session_model_costs`, the cost key and the kind flags all read it, so they cannot disagree.
    Every selected session counts, the Personal-paid ones too (EPMCDME-17260). `normalized=False` leaves out the
    normalised name,
    which the cost key and the flags never read (three regexp passes per group on a million groups). `live` keeps only
    the sessions of the CTE `live` (a stored read)."""
    model_name = normalized_model_name("c.model_name")
    normalized_column = (
        f"\n               {model_name}                                 AS normalized_model_name," if normalized else ""
    )
    return f"""(SELECT c.session_id,
               c.model_name                                 AS model_name,{normalized_column}
               sum(c.input_tokens)::bigint                  AS input_tokens,
               sum(c.output_tokens)::bigint                 AS output_tokens,
               sum(c.cache_read_tokens)::bigint             AS cache_read_tokens,
               sum(c.cache_creation_tokens)::bigint         AS cache_creation_tokens,
               sum(c.cache_creation_5m_tokens)::bigint      AS cache_creation_5m_tokens,
               sum(c.cache_creation_1h_tokens)::bigint      AS cache_creation_1h_tokens
        FROM {_token_rows(*_sessions_of(live))}
        WHERE true
        GROUP BY c.session_id, c.model_name) g"""


_RATE_COLUMNS = RATE_COLUMNS  # the name the reader and the page statements import


def rates_params(rates: Sequence[ModelRates]) -> dict[str, Any]:
    """Bind parameters of `session_cost_key_sql`: one array per rate column (None = missing), one entry per model, and
    the `session_rates.meta_params` of a read (the statement reads the price meta switch itself; a writer binds the
    one it read for its batch instead)."""
    unique = list({r.model: r for r in rates}.values())
    params: dict[str, Any] = {"rate_models": [r.model for r in unique]}
    for column in RATE_COLUMNS:
        params[f"rate_{column}"] = [None if getattr(r, column) is None else float(getattr(r, column)) for r in unique]
    return {**params, **meta_params(None)}


def chained_rate(column: str) -> str:
    """The rate a kind is priced at, the SQL twin of `ports.chained_rates`: its own rate, else the first present rate
    of its `RATE_FALLBACKS` chain (`coalesce(r.cache_write_1h, r.cache_write, r.input)`); NULL when all are missing.
    Needs the rate alias `r`. Every SQL pricer reads a rate only through it."""
    return f"coalesce({', '.join(f'r.{c}' for c in (column, *RATE_FALLBACKS[column]))})"


# The Formula (EPMCDME-17196): a rate row with no `input` rate prices nothing (the model is `unpriced`, NULL cost),
# whatever its other rates, so no term of such a row counts; `ports.chained_rates` gives `input` no fallback.
_HAS_INPUT = "r.input IS NOT NULL"


def _kind_term(tokens: str, column: str) -> str:
    return (
        f"CASE WHEN {tokens} > 0 AND {_HAS_INPUT} THEN {tokens}::float8 * coalesce({chained_rate(column)}, 0) "
        "ELSE 0 END"
    )


def cost_terms() -> str:
    """The per-kind cost terms of one token group, summed; needs the alias `g` (token group) and `r` (rates)."""
    return " + ".join(_kind_term(tokens, column) for tokens, column in zip(KIND_TOKENS, RATE_COLUMNS, strict=True))


def cache_read_term() -> str:
    """The cache-read kind's term of `cost_terms()` alone."""
    return _kind_term(KIND_TOKENS[RATE_COLUMNS.index("cache_read")], "cache_read")


def unpriced_test() -> str:
    """Boolean: some kind with tokens > 0 lacks its own rate (a model without rates counts, all its rates are NULL),
    whether or not a fallback of `chained_rate` priced it, or the row has usage and no `input` rate: the row is then
    `partial` (or `unpriced` without `priced_test`)."""
    used = " OR ".join(f"{tokens} > 0" for tokens in KIND_TOKENS)
    return (
        "("
        + " OR ".join(
            f"({tokens} > 0 AND r.{column} IS NULL)" for tokens, column in zip(KIND_TOKENS, RATE_COLUMNS, strict=True)
        )
        + f" OR (NOT ({_HAS_INPUT}) AND ({used})))"
    )


def priced_test() -> str:
    """Boolean: some kind with tokens > 0 has a rate, its own or a fallback of `chained_rate` (a zero rate is a rate):
    the usage of the group was priced, in part at least. A row with no `input` rate prices nothing (the Formula), so
    it is never this. A row with no used kind is neither this nor `unpriced_test`, so it is no evidence either way."""
    return (
        f"({_HAS_INPUT} AND ("
        + " OR ".join(
            f"({tokens} > 0 AND {chained_rate(column)} IS NOT NULL)"
            for tokens, column in zip(KIND_TOKENS, RATE_COLUMNS, strict=True)
        )
        + "))"
    )


def catalog_rates_join(alias: str, model_expr: str) -> str:
    """The catalog rates of the batch (`rates_params`) joined on `model_expr`, as `alias(model_name, <RATE_COLUMNS>)`;
    a model without an entry gets all-NULL rates. Only the catalog part of `EFFECTIVE_RATES_JOIN`."""
    return (
        "LEFT JOIN unnest($rate_models::text[], "
        + ", ".join(f"$rate_{c}::float8[]" for c in RATE_COLUMNS)
        + f") AS {alias}(model_name, "
        + ", ".join(RATE_COLUMNS)
        + f") ON {alias}.model_name = {model_expr}"
    )


RATES_JOIN = catalog_rates_join("r", "g.model_name")
# The rates every SQL pricer reads (alias `r`): the session's price meta for the models it lists, within the bound,
# else the catalog (`session_rates.effective_rates_join`). The form for a statement with no `session_dims` row of the
# token group's session: it joins it itself. Needs `rates_params` and `session_rates.meta_params`.
EFFECTIVE_RATES_JOIN = effective_rates_join(
    session_alias="pmd", model_expr="g.model_name", session_id_expr="g.session_id"
)
# The token groups of the window, computed once for the cost key and the kind flags of one statement.


def cost_groups_cte(live: bool = False) -> str:
    """`live`: only the groups of the sessions of the CTE `live` (the stored cost read prices the rest from
    `session_dims`)."""
    return f"g AS MATERIALIZED (SELECT * FROM {model_token_groups(normalized=False, live=live)})"


def cost_key_from_groups_sql() -> str:
    """`session_cost_key_sql` over the CTE `cost_groups_cte()`: `k(session_id, cost_key)`, same terms and rates."""
    return (
        f"(SELECT g.session_id, round(sum({cost_terms()})::numeric, 9) AS cost_key "
        f"FROM g {EFFECTIVE_RATES_JOIN} GROUP BY g.session_id) k"
    )


def kind_flags_from_groups_sql() -> str:
    """`model_flags_sql` over the CTE `cost_groups_cte()`: per raw model, `bool_or(kind tokens > 0)` of its
    (session, model) groups (after the clamp), as `fl(model_name, used_...)`. The T2 semantics, in the same
    statement as the key, so the groups are built once."""
    flags = ", ".join(
        f"bool_or({tokens} > 0) AS used_{column}" for tokens, column in zip(KIND_TOKENS, RATE_COLUMNS, strict=True)
    )
    return f"(SELECT g.model_name, {flags} FROM g GROUP BY g.model_name) fl"


def session_cost_key_sql() -> str:
    """The SQL twin of `CatalogPricer.price` summed per session, as a derived table `k(session_id, cost_key)`:
    the kind-to-rate table of `KIND_TOKENS` / `RATE_COLUMNS`, a kind with `tokens <= 0` skipped, a missing rate
    priced through its `chained_rate` fallbacks and counting as 0 only when the whole chain is missing (a model
    without rates). `cost_key` is `round(cost, 9)` as numeric. Needs `sel` and the
    `rates_params` of the models (rates are bound as float8) and `session_rates.meta_params`: a session's price meta
    prices the models it lists (`EFFECTIVE_RATES_JOIN`)."""
    return (
        f"(SELECT g.session_id, round(sum({cost_terms()})::numeric, 9) AS cost_key "
        f"FROM {model_token_groups()} {EFFECTIVE_RATES_JOIN} GROUP BY g.session_id) k"
    )


def model_flags_sql(live: bool = False) -> str:
    """Per raw model, whether any (session, model) token group of the window used each priced kind
    (`bool_or(kind tokens > 0)`, the cache split clamped on the group's sums), as the derived table
    `fl(model_name, used_input, used_output, used_cache_read, used_cache_write, used_cache_write_1h)`. It reads the
    same `model_token_groups` as the cost key and `kind_flags_from_groups_sql`, so the flags and the key cannot
    disagree about a split (a clamp per raw row would). Used only where no page statement carries the flags (an
    empty page or window). The only other producer of the kind flags; needs `sel` (and `live` with `live`)."""
    flags = ", ".join(
        f"bool_or({tokens} > 0) AS used_{column}" for tokens, column in zip(KIND_TOKENS, RATE_COLUMNS, strict=True)
    )
    groups = model_token_groups(normalized=False, live=live)
    return f"(SELECT g.model_name, {flags} FROM {groups} GROUP BY g.model_name) fl"


def stored_kind_flags_sql(keyed: bool = False) -> str:
    """The kind flags of the sessions of `sel` outside the CTE `live`, from their stored `models_used` and
    `kind_masks` (one mask per model, the bits of `KIND_BITS`): the distinct `(models_used, kind_masks)` pairs are
    grouped first (a handful), then unnested per model, so the per-session token groups are never built. The mask is
    the `tokens > 0` test of the same groups, so the flags equal `model_flags_sql`. As `sfl(model_name, used_...)`.
    `keyed`: `sel` already carries `models_used` and `kind_masks` (from the covering index), so `session_dims` is not
    joined."""
    used = ", ".join(f"bool_or(m.mask & {KIND_BITS[c]} <> 0) AS used_{c}" for c in RATE_COLUMNS)
    source = "FROM sel s" if keyed else "FROM sel s JOIN session_dims sd ON sd.session_id = s.session_id"
    owner = "s" if keyed else "sd"
    return f"""(SELECT m.model_name, {used}
        FROM (SELECT {owner}.models_used, {owner}.kind_masks
              {source}
              WHERE {owner}.models_used IS NOT NULL AND s.session_id NOT IN (SELECT session_id FROM live)
              GROUP BY {owner}.models_used, {owner}.kind_masks) grp,
             unnest(grp.models_used, grp.kind_masks) AS m(model_name, mask)
        GROUP BY m.model_name) sfl"""


def merged_kind_flags_sql(live_flags: str, keyed: bool = False) -> str:
    """The kind flags of a stored read, as `fl(model_name, used_...)`: `live_flags` (today's flags of the sessions of
    `live`, a derived table of the same columns) or-ed per model with `stored_kind_flags_sql` (every other session)."""
    used = ", ".join(f"bool_or(u.used_{c}) AS used_{c}" for c in RATE_COLUMNS)
    return (
        f"(SELECT u.model_name, {used} FROM (SELECT * FROM {live_flags} "
        f"UNION ALL SELECT * FROM {stored_kind_flags_sql(keyed)}) u GROUP BY u.model_name) fl"
    )


# The stored cost and stored cache-read cost (EPMCDME-18941) of a (session, model) group, read next to live tokens by
# the Python-priced reads (Sessions list, Sessions detail, project funding buckets). `m` is the alias of the stored
# rows; a session in `live` (the sessions of S) has none, so its rows price live. The source joins `sel` (a join, never
# `IN (subselect)`: 18 s on 600K sessions) and needs the CTE `live`. Without the stored form the columns are NULL (all
# rows price live).
STORED_COST_COLUMNS = (
    "m.priced_cost_usd AS stored_cost_usd, m.price_status, m.priced_cache_read_cost_usd AS stored_cache_read_cost_usd"
)
NO_STORED_COST = (
    "NULL::numeric AS stored_cost_usd, NULL::text AS price_status, NULL::numeric AS stored_cache_read_cost_usd"
)
STORED_COST_SOURCE = """(SELECT sm.session_id, sm.model_name, sm.priced_cost_usd, sm.price_status,
                       sm.priced_cache_read_cost_usd AS priced_cache_read_cost_usd
                FROM session_model_groups sm
                JOIN sel x ON x.session_id = sm.session_id
                LEFT JOIN live l ON l.session_id = sm.session_id
                WHERE l.session_id IS NULL)"""
