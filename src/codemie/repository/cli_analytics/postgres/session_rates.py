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

"""The per-session rate source of the stored and live cost (EPMCDME-17196, Step 3): the session's own `price_meta`
prices the models it lists, the catalog prices every other model.

One SQL fragment (`effective_rates_join`) joins, per token row, the catalog rates of the batch (`RATES_JOIN`, bound as
`rates_params`) and the meta entry of the row's model from the `session_dims` row of its session, then exposes the
rates the row is priced at under the alias `r` (the columns of `RATE_COLUMNS`, so every pricer of `cost_key_sql` reads
it unchanged) plus `r.meta_bounded`. The rule, per (session, model):

- the meta entry is found under the row's own model name, else, for a route name (with '/'), under the plain name it
  routes (`route_identity.routed_predicate`: same normalised name up to a trailing 8-digit date);
- a found entry with at least one rate replaces the catalog row whole: a missing meta rate goes through the shared rate
  chain (`cost_key_sql.chained_rate`) within the meta rates, never from the catalog;
- it is used only within the bound (AR-2), checked for every rate the meta has: within `[1/ratio, ratio]` of the
  catalog's own positive rate of that kind, else (the catalog has no rate of that kind, a zero one, or no entry for
  the model at all) at most `META_RATE_CEILING`. An entry outside the bound prices from the catalog and sets
  `r.meta_bounded`. `meta_within_bound` is the same rule in Python, for the service layer's live pricer;
- with the switch off (`session_sort_keys_control.price_meta_enabled`) no entry is found: the catalog alone. A NULL
  switch parameter (the readers) reads the switch in the statement.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import asyncpg

from codemie.repository.cli_analytics.postgres.kind_masks import RATE_COLUMNS

logger = logging.getLogger(__name__)

# AR-2: a meta rate more than this many times above or below the catalog's is not trusted. Revisit after the first
# parity run (D1).
META_RATE_RATIO_MAX = Decimal("10")
# A meta rate of a kind the catalog has no positive rate of its own for is taken only when it is at most this, USD per
# token.
META_RATE_CEILING = Decimal("0.001")
# A meta rate above this (or below 0) is no rate at all, in the statement and in `_meta_rates`: far beyond any bound,
# far inside float8, so reading a stored meta that skipped the ingest check never raises.
META_RATE_CAST_MAX = Decimal("1e300")
# The bind parameters of the fragment, next to `rates_params`' `$rate_models`, `$rate_input`, ...
ENABLED_PARAM = "$price_meta_enabled"
RATIO_PARAM = "$meta_rate_ratio"

# The switch: on, and not recorded as turned off by an operator (that wins); no row is off.
PRICE_META_ENABLED_SQL = (
    "SELECT coalesce(bool_and(price_meta_enabled AND NOT price_meta_operator_disabled), false) "
    "FROM session_sort_keys_control"
)


async def price_meta_enabled(conn: asyncpg.Connection) -> bool:
    """Whether the session price meta prices anything: read once per batch, bound as `ENABLED_PARAM`. Not bounded
    here: the caller wraps the call in `asyncio.timeout`."""
    return bool(await conn.fetchval(PRICE_META_ENABLED_SQL))


def meta_params(enabled: bool | None) -> dict[str, Any]:
    """The named bind parameters of `effective_rates_join` (`ENABLED_PARAM` / `RATIO_PARAM`). A writer binds the
    switch it read once for its batch; None (a read statement, through `cost_key_sql.rates_params`) lets the statement
    read the switch itself, once, in its own snapshot, with no round trip of its own."""
    return {ENABLED_PARAM[1:]: enabled, RATIO_PARAM[1:]: float(META_RATE_RATIO_MAX)}


def warn_bounded(rows: int, sessions: int) -> None:
    """One WARNING per batch for the meta entries the bound rejected (counts only: no names, no prices)."""
    if rows:
        logger.warning(
            f"cli_analytics: price meta outside the bound, priced from the catalog: rows={rows} sessions={sessions}"
        )


def _meta_rate(column: str) -> str:
    """One meta rate as float8, NULL (missing) unless it is a JSON number in `[0, META_RATE_CAST_MAX]`. A meta stored
    before the ingest check (`price_meta._is_price`) may hold a negative or a huge number: the `numeric` cast cannot
    overflow (jsonb holds numbers as numeric), the `float8` cast is reached only inside the range. Nested CASEs: SQL
    gives no evaluation order to AND."""
    num = f"(pm.v ->> '{column}')::numeric"
    return (
        f"CASE WHEN jsonb_typeof(pm.v -> '{column}') = 'number' THEN "
        f"CASE WHEN {num} BETWEEN 0 AND {META_RATE_CAST_MAX} THEN {num}::float8 END END"
    )


def _within_bound(ratio_param: str) -> str:
    """Boolean over the meta rates `pv` and the catalog rates `rc`: the AR-2 bound, per kind (`meta_within_bound`)."""
    ratio = f"{ratio_param}::float8"
    return " AND ".join(
        f"(pv.{c} IS NULL OR CASE WHEN rc.{c} > 0 THEN pv.{c} BETWEEN rc.{c} / {ratio} AND rc.{c} * {ratio} "
        f"ELSE pv.{c} BETWEEN 0 AND {META_RATE_CEILING}::float8 END)"
        for c in RATE_COLUMNS
    )


def meta_within_bound(meta: Sequence[float | None], catalog: Sequence[float | None]) -> bool:
    """The AR-2 bound of `_within_bound` in Python, over the meta and catalog rates in `RATE_COLUMNS` order (None =
    missing): every meta rate is within `[1/META_RATE_RATIO_MAX, META_RATE_RATIO_MAX]` of the catalog's positive rate
    of its kind, else at most `META_RATE_CEILING`. The same float arithmetic as the statement's `float8`."""
    ratio, ceiling = float(META_RATE_RATIO_MAX), float(META_RATE_CEILING)
    for rate, anchor in zip(meta, catalog, strict=True):
        if rate is None:
            continue
        if anchor is not None and anchor > 0:
            if not anchor / ratio <= rate <= anchor * ratio:
                return False
        elif not 0 <= rate <= ceiling:  # a negative (or NaN) rate is never within the bound
            return False
    return True


def price_meta_models_column(session_alias: str) -> str:
    """The select-list column `price_meta_models` of a Python-priced read: the `models` object of the session's
    `price_meta` (alias `session_alias`, a `session_dims` row) while the switch is on (read in the statement, as
    `effective_rates_join` with a NULL switch parameter), else NULL. The live pricer applies the bound and the chain."""
    models = f"{session_alias}.price_meta -> 'models'"
    return (
        f"CASE WHEN ({PRICE_META_ENABLED_SQL}) AND jsonb_typeof({models}) = 'object' "
        f"THEN {models} END AS price_meta_models"
    )


def effective_rates_join(
    *,
    session_alias: str,
    model_expr: str,
    enabled_param: str = ENABLED_PARAM,
    ratio_param: str = RATIO_PARAM,
    session_id_expr: str | None = None,
) -> str:
    """The join that gives a token row its rates under the alias `r` (the `RATE_COLUMNS`, `model_name`, and
    `meta_bounded`: the session's meta lists the model but the bound rejected it, which B4 marks failed). Needs the
    `rates_params` of the batch and `meta_params`. `session_alias` is the statement's `session_dims` row of the token
    row's session, placed before the fragment; with `session_id_expr` the fragment joins it itself under that alias."""
    # Imported here: cost_key_sql builds EFFECTIVE_RATES_JOIN from this function, so a module import would be a cycle.
    from codemie.repository.cli_analytics.postgres.cost_key_sql import catalog_rates_join
    from codemie.repository.cli_analytics.postgres.route_identity import routed_predicate

    s, m = session_alias, model_expr
    own = f"LEFT JOIN session_dims {s} ON {s}.session_id = {session_id_expr} " if session_id_expr is not None else ""
    models = f"{s}.price_meta -> 'models'"
    enabled = f"coalesce({enabled_param}::boolean, ({PRICE_META_ENABLED_SQL}))"
    meta = f"CASE WHEN {enabled} AND jsonb_typeof({models}) = 'object' THEN {models} END"
    matches = (
        f"CASE WHEN pm_e.key = {m} THEN true WHEN strpos(pm_e.key, '/') = 0 "
        f"THEN {routed_predicate(m, 'pm_e.key')} ELSE false END"
    )
    found = " OR ".join(f"pv.{c} IS NOT NULL" for c in RATE_COLUMNS)
    rates = ", ".join(f"CASE WHEN pu.use_meta THEN pv.{c} ELSE rc.{c} END AS {c}" for c in RATE_COLUMNS)
    return (
        f"{own}{catalog_rates_join('rc', m)} "  # noqa: S608 - code constants and trusted fragments; values are bound
        f"LEFT JOIN LATERAL (SELECT pm_e.value AS v FROM jsonb_each({meta}) AS pm_e(key, value) "
        f"WHERE jsonb_typeof(pm_e.value) = 'object' AND {matches} "
        f'ORDER BY pm_e.key = {m} DESC, pm_e.key COLLATE "C" LIMIT 1) pm ON true '
        f"CROSS JOIN LATERAL (SELECT {', '.join(f'{_meta_rate(c)} AS {c}' for c in RATE_COLUMNS)}) pv "
        f"CROSS JOIN LATERAL (SELECT ({found}) AS listed, ({found}) AND ({_within_bound(ratio_param)}) AS use_meta) pu "
        f"CROSS JOIN LATERAL (SELECT rc.model_name, {rates}, "
        f"coalesce(pu.listed AND NOT pu.use_meta, false) AS meta_bounded) r"
    )
