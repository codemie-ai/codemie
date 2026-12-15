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

"""Money of CLI Analytics sessions and dispatches, priced from their token sums at each session's effective rates: its
price meta for the models it lists (a row's `price_meta_models`, or the one session's meta the detail passes), within
the AR-2 bound, the catalog for every other model (`CatalogPricer`)."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Any

from codemie.service.analytics.handlers.coding_agent_pricing import (
    CatalogPricer,
    MetaModels,
    TokenCounts,
    kind_tokens,
    unpriced_display_names,
)

logger = logging.getLogger(__name__)


def _i(value: Any) -> int:
    """`value` to the nearest int, not truncated: a fallback dispatch's token sums are `request_share` fractions
    (reader.py's request_shares), and int() truncating them toward zero would drop up to one token per field."""
    if value is None:
        return 0
    try:
        return round(float(value))
    except (TypeError, ValueError):
        return 0


def _s(value: Any) -> str:
    return "" if value is None else str(value)


def _optional_int(value: Any) -> int | None:
    return None if value is None else _i(value)


@dataclass
class SessionMoney:
    """Catalog money of one request, every value summed from the same priced (session, model) rows."""

    pricer: CatalogPricer
    total: float = 0.0
    cache_read: float = 0.0
    by_session: dict[str, float] = dataclass_field(default_factory=dict)
    cache_read_by_session: dict[str, float] = dataclass_field(default_factory=dict)
    by_model: dict[str, float] = dataclass_field(default_factory=dict)
    unpriced_by_session: dict[str, set[str]] = dataclass_field(default_factory=dict)

    def of_sessions(self, session_ids: list[str]) -> float:
        return sum(self.by_session.get(sid, 0.0) for sid in session_ids)

    def session_pricing(self, session_id: str | None = None) -> dict[str, Any]:
        """`cost_incomplete` and `unpriced_models` of ONE session's `cost_usd`: the models of its own rows that had
        tokens without a price, never the window's (EPMCDME-17152). `session_id` None reads every priced row, for the
        detail's rows, which are one session's and carry no id."""
        if session_id is None:
            names = set().union(*self.unpriced_by_session.values())
        else:
            names = self.unpriced_by_session.get(session_id, set())
        return {"cost_incomplete": bool(names), "unpriced_models": unpriced_display_names(names)}


def token_counts(row: dict[str, Any]) -> TokenCounts:
    return TokenCounts(
        input=_i(row.get("input_tokens")),
        output=_i(row.get("output_tokens")),
        cache_read=_i(row.get("cache_read_tokens")),
        cache_creation=_i(row.get("cache_creation_tokens")),
        cache_5m=_optional_int(row.get("cache_creation_5m_tokens")),
        cache_1h=_optional_int(row.get("cache_creation_1h_tokens")),
    )


def _has_usage(row: dict[str, Any]) -> bool:
    """True when the row carries a positive token count of any priced kind: the same zero-token test
    `CatalogPricer.price` applies, so a row it skips is no usage here either."""
    return any(tokens > 0 for tokens in kind_tokens(token_counts(row)))


_STORED_STATUSES = ("priced", "partial")


def stored_cost(row: dict[str, Any]) -> float | None:
    """The cost frozen in `session_model_groups` for this (session, model) row, or None when the row prices live: a
    `price_status` of priced/partial WITH a cost is a stored row; no status, `unpriced` or a damaged row (a status and
    no cost) is not, so a cost is never NULL and never a silent 0 (read-stored-cost-on-pages, the per-row rule)."""
    if row.get("price_status") in _STORED_STATUSES and row.get("stored_cost_usd") is not None:
        return float(row["stored_cost_usd"])
    return None


def stored_cache_read(row: dict[str, Any]) -> float | None:
    """The cache-read cost frozen next to the stored cost of this row (EPMCDME-18941), or None: a row that prices live
    (`stored_cost` None), or a legacy stored row whose cache-read was stored before the column existed (NULL until
    `sort_keys_cli backfill-cache-read` fills it)."""
    if stored_cost(row) is None or row.get("stored_cache_read_cost_usd") is None:
        return None
    return float(row["stored_cache_read_cost_usd"])


def _meta_of(row: dict[str, Any], meta_models: MetaModels) -> MetaModels:
    """The session meta a row prices with: the one given (the detail's session), else the row's own column."""
    return meta_models if meta_models is not None else row.get("price_meta_models")


def price_row(
    pricer: CatalogPricer, row: dict[str, Any], model: str, counts: TokenCounts, meta_models: MetaModels = None
) -> tuple[float, bool, bool]:
    """(cost, missing, priced) of one (session, model) row by the one per-row rule: a stored row keeps its frozen
    amount and its flag (`missing` only for a stored `partial`, recorded in the pricer's unpriced models), so a
    later catalog change does not flag it; every other row prices live at `pricer`, with its session's meta
    (`meta_models`, else the row's `price_meta_models`). `priced` is the evidence that some used token kind had a
    rate."""
    stored = stored_cost(row)
    if stored is None:
        meta = _meta_of(row, meta_models)
        cost, missing = pricer.price_flagged(model, counts, meta)
        return cost, missing, pricer.prices_some_usage(model, counts, meta)
    missing = row["price_status"] == "partial"
    if missing:
        pricer.record_unpriced([model])
    return stored, missing, _has_usage(row)


def cost_available(rows: Iterable[dict[str, Any]], pricer: CatalogPricer, meta_models: MetaModels = None) -> bool:
    """The one rule behind `cost_available`. Zero-token rows are no usage; a session with no usage is a known
    $0.00 cost (EPMCDME-17138). Otherwise the cost is known when at least one usage row's model has a catalog
    price, so a session whose models are all missing from the catalog is not read as free. A model priced for only
    some of the token kinds it used (no cache-read rate, say) still counts as priced: the session keeps
    `cost_available: true`, the model is listed in `unpriced_models` and the cost is understated (the UI marks it).
    A stored priced/partial row with usage is priced whatever the catalog says now: its amount is frozen. A model the
    session's meta prices (`price_row`'s meta) is priced too."""
    usage = [row for row in rows if _has_usage(row)]
    return not usage or any(
        stored_cost(row) is not None or pricer.is_priced(_s(row.get("model_name")), _meta_of(row, meta_models))
        for row in usage
    )


def unpriced_session_ids(rows: list[dict[str, Any]], pricer: CatalogPricer) -> set[str]:
    """Sessions of the (session, model) rows whose cost is not available: usage, none of it priced."""
    rows_by_session: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        rows_by_session.setdefault(_s(row.get("session_id")), []).append(row)
    return {sid for sid, session_rows in rows_by_session.items() if not cost_available(session_rows, pricer)}


def dispatch_money(pricer: CatalogPricer, row: dict[str, Any], meta_models: MetaModels = None) -> float:
    """A dispatch's money: its per-model token sums priced with its session's meta (`meta_models`). A parent-window
    fallback's sums are already its request_share of every sibling window a request falls in
    (get_session_detail_dispatches), so no further split is needed here."""
    return sum(pricer.price(_s(m.get("model_name")), token_counts(m), meta_models) for m in row.get("models") or [])


def price_session_models(
    rows: list[dict[str, Any]], pricer: CatalogPricer | None = None, meta_models: MetaModels = None
) -> SessionMoney:
    """Price each (session, model) row of `get_session_model_costs` once, at its session's effective rates
    (`price_row`), and sum it every way. The warning covers whatever `pricer` priced before, so a caller pricing more
    rows passes its pricer."""
    money = SessionMoney(pricer=pricer or CatalogPricer())
    for row in rows:
        sid = _s(row.get("session_id"))
        model = _s(row.get("model_name"))
        counts = token_counts(row)
        meta = _meta_of(row, meta_models)
        cost, missing, _ = price_row(money.pricer, row, model, counts, meta)
        if missing:
            money.unpriced_by_session.setdefault(sid, set()).add(model)
        cache_read = stored_cache_read(row)
        if cache_read is None:
            cache_read = money.pricer.price(model, TokenCounts(cache_read=counts.cache_read), meta)
            if stored_cost(row) is not None:
                # a legacy stored row (no stored cache-read yet): the live effective rate, never above its frozen cost
                cache_read = min(cache_read, cost)
        money.total += cost
        money.cache_read += cache_read
        money.by_session[sid] = money.by_session.get(sid, 0.0) + cost
        money.cache_read_by_session[sid] = money.cache_read_by_session.get(sid, 0.0) + cache_read
        normalized = _s(row.get("normalized_model_name"))
        if normalized:
            money.by_model[normalized] = money.by_model.get(normalized, 0.0) + cost
    if money.pricer.unpriced:
        logger.warning(
            "cli_analytics: no catalog price for some tokens of models %s - "
            "every money value (cost, cache-read cost, bloat, wasted) is understated",
            money.pricer.unpriced,
        )
    return money
