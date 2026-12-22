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
from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import product
from typing import Any

from codemie.configs.llm_config import CostConfig, LiteLLMModels, LLMModel
from codemie.repository.cli_analytics.ports import RATE_FALLBACKS, ModelRates, chained_rates
from codemie.repository.cli_analytics.postgres.price_meta import is_price
from codemie.repository.cli_analytics.postgres.session_rates import META_RATE_CAST_MAX, meta_within_bound
from codemie.service.llm_service.llm_service import llm_service

logger = logging.getLogger(__name__)


_BEDROCK_CLAUDE_VERSION = re.compile(r"(anthropic\.claude-[a-z0-9.-]*?)-v1$", re.IGNORECASE)
_ROUTE_PREFIX = re.compile(r"^(bedrock/([a-z0-9-]+\.)?anthropic\.|vertex_ai/|anthropic/(anthropic\.)?)", re.IGNORECASE)
_ROUTING_PREFIX = re.compile(r"^(bedrock/)?(converse|invoke)/", re.IGNORECASE)
_PROVIDER_PREFIX = re.compile(r"^([a-z0-9-]+\.)?anthropic\.", re.IGNORECASE)
_VERSION_TAG = re.compile(r"(\d{8})-v\d+:\d+$")
_VERTEX_DATE = re.compile(r"@(\d{8})$")
_VERSION_DOT = re.compile(r"(?<=\d)\.(?=\d)")
_DATE_STAMP = re.compile(r"\d{8}")
_CATALOG_VARIANT_SUFFIX = re.compile(r"(-\d{8})?(-vertex)?$")
_TRAILING_DATE = re.compile(r"-\d{8}$")


def normalize_model(model: str) -> str:
    """Canonical model id: same rules as its SQL twin `normalized_model_name` (first a trailing '-v1' with no colon
    after a Bedrock id `anthropic.claude-…`, so `bedrock/eu.anthropic.claude-opus-4-6-v1` becomes `claude-opus-4-6`;
    then LiteLLM route prefixes `bedrock/[<region>.]anthropic.`, `vertex_ai/`, `anthropic/anthropic.`, `anthropic/`, the
    Bedrock wrapper, routing and region/provider prefixes, a '-v1:0' tag that follows an 8-digit date stamp, and
    Vertex's `@YYYYMMDD` becomes `-YYYYMMDD`; last, the version dot of a `claude-*` id is dashed:
    claude-sonnet-4.6 -> claude-sonnet-4-6, the form the catalog prices)."""
    model = _BEDROCK_CLAUDE_VERSION.sub(r"\g<1>", model)
    model = _ROUTE_PREFIX.sub("", model)
    model = _ROUTING_PREFIX.sub("", model)
    model = _PROVIDER_PREFIX.sub("", model)
    model = _VERSION_TAG.sub(r"\g<1>", model)
    model = _VERTEX_DATE.sub(r"-\g<1>", model)
    return _VERSION_DOT.sub("-", model) if model[:7].lower() == "claude-" else model


def unpriced_display_names(models: Iterable[str]) -> list[str]:
    """Unpriced model names as the API reports them: normalised (a route becomes its plain name), deduplicated,
    sorted; an empty name stays empty."""
    return sorted({normalize_model(model) for model in models})


def _identity_cost(costs: list[CostConfig | None], model: str, tier: str, field: str) -> CostConfig | None:
    """Choose a tariff within one matched identity; shared bases keep first-priced catalog order."""
    priced = [cost for cost in costs if cost is not None]
    if not priced:
        return None
    if any(cost != priced[0] for cost in priced):
        logger.warning("cli_analytics: conflicting catalog tariffs for model %s at %s.%s", model, tier, field)
        if field == "deployment_name":
            return None
    return priced[0]


def lookup_cost_config(model: str, fetched: LiteLLMModels | None = None) -> CostConfig | None:
    """Return the CostConfig for the model from the runtime catalog, or None if not priced.

    `fetched`, when given, replaces the runtime catalog and the route map with its own chat models and route prices:
    the CLI analytics refresher resolves a name the runtime catalog does not price against a fresh LiteLLM answer
    (EPMCDME-18941) with the same rules.

    A name with `/` is first matched exactly against the LiteLLM route map (each deployment's own price); a route
    outside it prices at its plain name below, as does a route whose price in the map has no usable rate. The catalog
    is ``llm_service.get_all_llm_model_info()``: the LiteLLM proxy's models when the proxy is on, the YAML config
    otherwise. Resolve the raw, unwrapped, then normalised name, preferring exact deployment names over shared base
    names. A shared base name retains the catalog's first-priced-entry order; missing tariffs for that same identity
    do not hide a priced duplicate. A matched catalog identity with no tariff never falls through to another catalog
    identity. Only the normalised-alias tiers compare
    different deployments, so all their tariffs must agree (including missing tariffs). The last tier, reached only
    when no alias matched and the name carries no 8-digit date, also matches catalog names with their trailing date
    or `-vertex` removed (the catalog side only, so a dated name never prices at another date). Conflicting exact
    deployment tariffs are also left unpriced. No fallback to another price list or to the default model: a price
    is exact or absent.
    """
    route_cost = _route_cost(model, fetched)
    if route_cost is not None:
        return route_cost
    catalog = llm_service.get_all_llm_model_info() if fetched is None else fetched.chat_models
    unwrapped = _ROUTING_PREFIX.sub("", model)
    normalized = normalize_model(model)
    names = (("raw", model), ("unwrapped", unwrapped), ("normalized", normalized))
    for (tier, name), field in product(names, ("deployment_name", "base_name")):
        matches = [m for m in catalog if getattr(m, field) == name]
        if matches:
            return _identity_cost([m.cost for m in matches], model, tier, field)
    costs = _alias_costs(catalog, normalized)
    if not costs:
        return None
    if any(cost != costs[0] for cost in costs):
        logger.warning("cli_analytics: ambiguous catalog tariffs for model %s at normalized_alias", model)
        return None
    return costs[0]


def _route_cost(model: str, fetched: LiteLLMModels | None = None) -> CostConfig | None:
    """The route's own price from the LiteLLM route map (that of `fetched`, when given); None for a plain name, a route
    outside the map and a route whose price there has no usable rate."""
    if "/" not in model:
        return None
    route_cost = llm_service.get_route_cost(model) if fetched is None else fetched.route_costs.get(model)
    if route_cost is None:
        return None
    if _has_usable_rate(route_cost):
        return route_cost
    logger.debug("cli_analytics: route %s has no usable rate in the route map, priced by its plain name", model)
    return None


def _alias_costs(catalog: Sequence[LLMModel], normalized: str) -> list[CostConfig | None]:
    """Tariffs of the catalog entries whose normalised name is `normalized`; when there is none and the name
    carries no 8-digit date, of the entries that match with their trailing date or `-vertex` removed."""
    costs = [
        m.cost
        for m in catalog
        if normalized in (normalize_model(m.base_name or ""), normalize_model(m.deployment_name or ""))
    ]
    if costs or _DATE_STAMP.search(normalized):
        return costs
    return [
        m.cost
        for m in catalog
        if normalized
        in (
            _CATALOG_VARIANT_SUFFIX.sub("", normalize_model(m.base_name or "")),
            _CATALOG_VARIANT_SUFFIX.sub("", normalize_model(m.deployment_name or "")),
        )
    ]


def _has_usable_rate(cost: CostConfig) -> bool:
    """Zero input and output with no positive cache-read rate is no price, not a free model."""
    return bool(cost.input or cost.output or (cost.cache_read_input_token_cost or 0) > 0)


# Bump with any change of how `lookup_cost_config` or `normalize_model` resolve a raw name to a rate that neither the
# catalog nor the route map shows: a stored cost key priced by the previous resolution is then re-priced.
PRICING_LOGIC_VERSION = 1


def catalog_rate_fingerprint() -> dict[str, ModelRates]:
    """Everything `lookup_cost_config` reads, as a rate set to version (`rates_version`): every catalog entry in catalog
    order (the first-priced entry of a shared base name wins), with its deployment and base names and its whole tariff.
    The key carries the full tariff, whose every field takes part in the conflict checks, and the values the priced
    rates. Equal fingerprints resolve every raw model name, alias or not, to the same rates. With entries it also
    carries every route price of the LiteLLM route map (`_route_cost` reads it before the catalog) and
    `PRICING_LOGIC_VERSION`. An empty catalog stays an empty rate set: it is the version no stamp is trusted under."""
    entries: dict[str, ModelRates] = {}
    for index, m in enumerate(llm_service.get_all_llm_model_info()):
        tariff = json.dumps(m.cost.model_dump(), sort_keys=True) if m.cost is not None else "-"
        key = f"{index}|{m.deployment_name or ''}|{m.base_name or ''}|{tariff}"
        usable = m.cost is not None and _has_usable_rate(m.cost)
        entries[key] = ModelRates(key, *_kind_rates(m.cost)) if usable and m.cost is not None else ModelRates(key)
    if not entries:
        return entries
    entries[f"logic|{PRICING_LOGIC_VERSION}"] = ModelRates("logic")
    for route, cost in sorted(llm_service.get_route_costs().items()):
        key = f"route|{route}|{json.dumps(cost.model_dump(), sort_keys=True)}"
        entries[key] = ModelRates(key, *_kind_rates(cost)) if _has_usable_rate(cost) else ModelRates(key)
    return entries


@dataclass(frozen=True)
class TokenCounts:
    """Token counts of one model group; ``cache_5m`` / ``cache_1h`` are None when the source has no split."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_creation: int = 0
    cache_5m: int | None = None
    cache_1h: int | None = None


def kind_tokens(counts: TokenCounts) -> tuple[int, int, int, int, int]:
    """Tokens per priced kind: input, output, cache read, cache write (5m + unsplit), cache write 1h.
    The cache split never prices more than the cache write it splits."""
    cache_1h = min(counts.cache_1h or 0, counts.cache_creation)
    cache_5m = min(counts.cache_5m or 0, counts.cache_creation - cache_1h)
    unsplit = counts.cache_creation - cache_1h - cache_5m
    return counts.input, counts.output, counts.cache_read, cache_5m + unsplit, cache_1h


def _kind_rates(cost: CostConfig) -> tuple[float | None, ...]:
    """The kind-to-rate table, in `kind_tokens` order; the one place that maps a kind to its catalog rate."""
    return (
        cost.input,
        cost.output,
        cost.cache_read_input_token_cost,
        cost.cache_creation_input_token_cost,
        cost.cache_creation_input_token_cost_above_1hr,
    )


# A session's price meta, as the Python-priced reads carry it (`session_rates.price_meta_models_column`): the `models`
# object of the session's `price_meta` while the switch is on, else None; a JSON text or a decoded mapping.
MetaModels = str | Mapping[str, Any] | None
_META_RATE_KEYS = tuple(RATE_FALLBACKS)  # the meta's rate names, in `kind_tokens` order
_CAST_MAX = float(META_RATE_CAST_MAX)  # a larger meta rate is missing, as in the statement


def meta_models_of(value: MetaModels) -> Mapping[str, Any] | None:
    """The `models` mapping of a session's price meta (`MetaModels`), None when there is none or it is not an object."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, Mapping) else None


def meta_entry(models: Mapping[str, Any], model: str) -> Mapping[str, Any] | None:
    """The meta entry of a raw model name, the rule of `session_rates.effective_rates_join`: its own name first; for a
    route name (with '/') else the first plain name (no '/', by code point, as `COLLATE "C"`) it routes, i.e. with the
    same normalised name up to a trailing 8-digit date (`route_identity.routed_predicate`)."""
    own = models.get(model)
    if isinstance(own, Mapping):
        return own
    if "/" not in model:
        return None
    routed = _TRAILING_DATE.sub("", normalize_model(model))
    for key in sorted(models):
        entry = models[key]
        if isinstance(entry, Mapping) and "/" not in key and _TRAILING_DATE.sub("", normalize_model(key)) == routed:
            return entry
    return None


def _meta_rates(entry: Mapping[str, Any]) -> tuple[float | None, ...]:
    """The entry's rates in `kind_tokens` order; a value that is not a JSON number, is negative, not finite or beyond
    `META_RATE_CAST_MAX` is missing, as in the statement (`session_rates._meta_rate`): a stored meta that skipped the
    ingest check never raises here."""
    return tuple(
        float(v) if v is not None and is_price(v) and v <= _CAST_MAX else None
        for v in (entry.get(key) for key in _META_RATE_KEYS)
    )


def model_rates_for(model: str, fetched: LiteLLMModels | None = None) -> ModelRates:
    """Catalog rates of a raw model name (all None when it has no catalog entry); `fetched` as `lookup_cost_config`."""
    if not model:
        return ModelRates(model=model)
    cost = lookup_cost_config(model) if fetched is None else lookup_cost_config(model, fetched)
    if cost is None or not _has_usable_rate(cost):  # a zero-rate entry is no price, as in `CatalogPricer`
        return ModelRates(model=model)
    return ModelRates(model, *_kind_rates(cost))


class CatalogPricer:
    """Prices token counts at the platform catalog; one instance per API request.

    Each distinct model name is resolved once. A token kind without its own price is priced through the shared rate
    chain (`ports.RATE_FALLBACKS`: 1h write -> 5m write -> input, cache read or write -> input); a model that used such
    a kind, or with no catalog entry at all, lands in ``unpriced`` (partial), and tokens no rate of the chain prices
    contribute 0. An entry with zero input and
    output rates and no positive cache-read rate has no usable rate and counts as a missing entry.

    Given a session's price meta (`meta_models`), a model it lists prices at the session's effective rates, exactly as
    the SQL readers and the stored cost (`session_rates.effective_rates_join`): the meta entry (`meta_entry`) with at
    least one rate replaces the catalog rates whole when it is within the AR-2 bound (`meta_within_bound`), a missing
    meta rate going through the chain within the meta; otherwise the catalog.
    """

    def __init__(self) -> None:
        self.catalog_source = llm_service.catalog_source()
        self._costs: dict[str, CostConfig | None] = {}
        self._unpriced: set[str] = set()
        self._effective: dict[tuple[str, str], tuple[float | None, ...] | None] = {}  # by (model, meta JSON text)

    @property
    def unpriced(self) -> list[str]:
        return sorted(self._unpriced)

    def _cost(self, model: str) -> CostConfig | None:
        if model not in self._costs:
            cost = lookup_cost_config(model) if model else None
            self._costs[model] = cost if cost is not None and _has_usable_rate(cost) else None
        return self._costs[model]

    def _rates(self, model: str, meta_models: MetaModels = None) -> tuple[float | None, ...] | None:
        """The rates `model` prices at, in `kind_tokens` order: the session's meta entry within the bound, else the
        catalog's; None when neither prices it, and when the chosen rate row has no `input` rate (the Formula: such a
        model is unpriced, its other rates price nothing; a meta entry is never filled from the catalog)."""
        rates = self._resolved_rates(model, meta_models)
        return None if rates is None or rates[0] is None else rates

    def _resolved_rates(self, model: str, meta_models: MetaModels = None) -> tuple[float | None, ...] | None:
        if meta_models is None:
            cost = self._cost(model)
            return None if cost is None else _kind_rates(cost)
        if isinstance(meta_models, str):
            key = (model, meta_models)
            if key not in self._effective:
                self._effective[key] = self._effective_rates(model, meta_models_of(meta_models))
            return self._effective[key]
        return self._effective_rates(model, meta_models_of(meta_models))

    def _effective_rates(self, model: str, models: Mapping[str, Any] | None) -> tuple[float | None, ...] | None:
        cost = self._cost(model)
        catalog = None if cost is None else _kind_rates(cost)
        entry = meta_entry(models, model) if models else None
        if entry is not None:
            meta = _meta_rates(entry)
            if any(rate is not None for rate in meta) and meta_within_bound(meta, catalog or (None,) * len(meta)):
                return meta
        return catalog

    def is_priced(self, model: str, meta_models: MetaModels = None) -> bool:
        """True when the model has a usable price (the session's meta entry within the bound, or a catalog entry),
        whatever the token counts; a zero-rate catalog entry counts as missing. It records nothing."""
        return self._rates(model, meta_models) is not None

    def price(self, model: str, counts: TokenCounts, meta_models: MetaModels = None) -> float:
        return self.price_flagged(model, counts, meta_models)[0]

    def price_flagged(self, model: str, counts: TokenCounts, meta_models: MetaModels = None) -> tuple[float, bool]:
        """`price`, and whether some of these tokens had no price (the model is then in `unpriced`)."""
        tokens_by_kind = kind_tokens(counts)
        own = self._rates(model, meta_models)
        total, missing = 0.0, False
        if own is None:
            # A kind is used when its tokens are positive, as for a catalogued model below and as in the SQL flags
            # (`bool_or(tokens > 0)`): a negative sum is not usage. `cache_creation` is the sum of the two write kinds.
            missing = any(tokens > 0 for tokens in tokens_by_kind)
        else:
            # A kind without its own rate is missing (partial) even when a fallback of the chain prices its tokens.
            for tokens, rate, priced_at in zip(tokens_by_kind, own, chained_rates(own), strict=True):
                if tokens <= 0:
                    continue
                missing = missing or rate is None
                if priced_at is not None:
                    total += tokens * priced_at
        if missing:
            self._unpriced.add(model)
        return total, missing

    def prices_some_usage(self, model: str, counts: TokenCounts, meta_models: MetaModels = None) -> bool:
        """Whether some used kind (tokens > 0) of these tokens has a rate, its own or a fallback of the chain, a zero
        rate included: the evidence that the usage was priced in part. The same rate resolution as `price_flagged`;
        tokens of no used kind are none."""
        own = self._rates(model, meta_models)
        if own is None:
            return False
        return any(
            tokens > 0 and rate is not None
            for tokens, rate in zip(kind_tokens(counts), chained_rates(own), strict=True)
        )

    def record_unpriced(self, models: Iterable[str]) -> None:
        """Record models already known to have tokens without a price (the unpriced models the database summed)."""
        self._unpriced.update(models)

    def unpriced_from_flags(self, rows: Iterable[tuple[str, Sequence[bool]]]) -> list[str]:
        """The models unpriced at the CATALOG, from per-kind "used" flags (`kind_tokens` order, true = tokens > 0): an
        uncatalogued model with any used kind, or a catalogued one missing the rate of a used kind. The flags carry no
        session, so a session's price meta cannot be applied here: these are the candidates, which the caller settles
        at the sessions' effective rates (the database's `priced_groups`) when the price meta may price them."""
        unpriced = []
        for model, used in rows:
            cost = self._cost(model)
            if cost is None:
                if any(used):
                    unpriced.append(model)
            elif any(flag and rate is None for flag, rate in zip(used, _kind_rates(cost), strict=True)):
                unpriced.append(model)
        return unpriced

    def record_unpriced_from_flags(self, rows: Iterable[tuple[str, Sequence[bool]]]) -> None:
        """Record the catalog-unpriced models of the flags (`unpriced_from_flags`): the whole answer when no session
        carries a price meta (the switch off); otherwise the caller records what it settled at effective rates."""
        self._unpriced.update(self.unpriced_from_flags(rows))
