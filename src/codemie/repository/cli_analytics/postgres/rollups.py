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

"""Rollup refresher: the PostgreSQL job that maintains the rollup tables.

Ingest queues `(day, session)` keys in `rollup_dirty` (see dirty.py); this job recomputes
each affected rollup slice from raw rows with DELETE + INSERT ... GROUP BY. Recomputing
is idempotent and absorbs late and out-of-order records, and the same job backfills
(`mark_dirty`).

Versioned claim, so ingest never waits for a recompute:
  1. read a batch of keys with their `version`, taking no lock;
  2. in one transaction, recompute every flagged family for those keys, then delete the
     keys whose `version` is still the one read.
A key marked again while its slice was being recomputed keeps its new version, so the
delete skips it and the next run recomputes it. Nothing committed can be missed:
  - a raw row committed before a recompute statement's snapshot is in that recompute;
  - a later one was committed by a transaction that bumped the key's version after
    step 1, so the key stays queued. If that transaction is still open when the delete
    runs, the delete waits for its row lock and then re-checks the version.
Ingest waits for this job only on that final delete, never on the recompute.
Readers see either the old or the new slice (MVCC); rollups trail raw data by at most
one refresh interval.

A batch that fails on its data is split until the key at fault is alone, and that key
is dropped, so one bad record cannot hold every later batch back. Keys of days whose raw
rows have passed retention are dropped unrecomputed: rebuilding such a slice from the few
late rows left would replace the totals it kept.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import date, timedelta

import asyncpg

from codemie.repository.cli_analytics.ports import CatchUpCatalog, ModelRates, RatesFor
from codemie.repository.cli_analytics.postgres.cost_key_sql import normalized_model_name
from codemie.repository.cli_analytics.postgres.cost_row_sql import (
    DAY_MODEL_NAMES_SQL,
    DAY_PRICING_PARAMS,
    DAY_PRICING_SQL,
    UNPRICED_DAY_MODEL_NAMES_SQL,
    UNPRICED_DAY_REPAIR_SQL,
    UNPRICED_REPAIR_PARAMS,
    PRICE_TOKEN_COLUMNS,
    SESSION_USAGE_KEY_COLUMNS,
)
from codemie.repository.cli_analytics.postgres.cost_key_sql import rates_params
from codemie.repository.cli_analytics.postgres.price_meta import MAX_BYTES as _PRICE_META_MAX_BYTES
from codemie.repository.cli_analytics.postgres.session_rates import meta_params, price_meta_enabled, warn_bounded
from codemie.repository.cli_analytics.postgres.dirty import (
    _CROSS_MIDNIGHT,
    _PROMPT_SUBMIT,
    _TURN_LOG_KINDS,
    USAGE_REQUEST_REACH,
    RollupFamily,
    touch_user_rollup_days,
)
from codemie.repository.cli_analytics.postgres.engine import CLIENT_TIMEOUT_MARGIN_S, AnalyticsPgEngine
from codemie.repository.cli_analytics.postgres.maintenance import TODAY_UTC_SQL
from codemie.repository.cli_analytics.postgres.otlp import MAX_KEY_BYTES, MAX_PATH_BYTES
from codemie.repository.cli_analytics.postgres.real_work_sql import (
    idle_compaction_at,
    real_model_request,
    real_work_filter,
)
from codemie.repository.cli_analytics.postgres.route_identity import group_model, routed_model_name
from codemie.repository.cli_analytics.postgres.session_activity import derive_session_activity
from codemie.repository.cli_analytics.postgres.session_derived import update_session_derived
from codemie.repository.cli_analytics.postgres.agent_call_attribution import (
    AGENT_CALL_TOOLS,
    agent_call_tool,
    carried_agent_ids,
)
from codemie.repository.cli_analytics.postgres.fork_attribution import (
    executed_agent_call_span,
    executed_tool_span,
    executed_tool_start,
    first_subagent_start,
    fork_of_counted_call,
    fork_of_dispatch,
    skill_end_agent_id,
)
from codemie.repository.cli_analytics.postgres.hook_row_sql import is_claude_code, names_subagent_session
from codemie.repository.cli_analytics.postgres.rates_version import EMPTY_RATES_VERSION
from codemie.repository.cli_analytics.postgres.session_derived import read_classifier_names
from codemie.repository.cli_analytics.postgres.meta_reprice import (
    META_LOCK_TIMEOUT_MS,
    META_REPRICE_BATCH,
    META_REPRICE_BUDGET_S,
    META_STATEMENT_TIMEOUT_MS,
    MetaRepriceResult,
    MetaRepriceSweep,
)
from codemie.repository.cli_analytics.postgres.session_sort_keys import (
    derive_session_sort_keys,
    unstamp_session_sort_keys,
)
from codemie.repository.cli_analytics.postgres.unpriced_repair import UnpricedRepair, unpriced_names
from codemie.repository.cli_analytics.vocabulary import (
    ACTIVE_TIME_METRICS,
    ACTIVITY_HOOK_TYPES,
    BUILTIN_COMMAND_NAMES,
    CLAUDE_CODE_AUTO_PROMPT_PREFIXES,
    CREATE_COMMAND_TOOL,
    DIMENSION_HOOK_TYPES,
    START_HOOK_TYPES,
    EDIT_TOOLS,
    LINES_METRICS,
    PASTED_CONTENT_TAG_SQL,
    PATCH_TOOL,
    SENTINEL_EXACT,
    SENTINEL_PREFIX_RAW,
    SENTINEL_PREFIX_TRIMMED,
    SKILL_DISPATCH_EVENT,
    WRITE_TOOLS,
    EventKind,
    SpanKind,
)

logger = logging.getLogger(__name__)

# Failures that come back whenever the same keys are recomputed, and fast: a value PostgreSQL
# rejects, or one too large for an index row (54000). The batch is split to find the key.
_REJECTED_DATA = (asyncpg.DataError, asyncpg.exceptions.ProgramLimitExceededError)
# A recompute past its time limit (57014) is a key too large to recompute in time, or passing
# load. The keys of a batch that timed out are flagged `alone`: whichever pod refreshes next
# takes them one at a time. A key that times out alone is not due again for _DEFER_STEP_S times
# its timeouts so far (passing load cannot run up its strikes in one go), and is dropped after
# this many timeouts in a row. rollup_dirty holds that state, so every pod sees it and a
# restart keeps it.
_TIMEOUT_STRIKES = 3
_DEFER_STEP_S = 600
# Waiting longer for a lock fails the run like any transient error: the next run retries it.
_LOCK_TIMEOUT_MS = 30_000

# One transaction may recompute thousands of slices; it gets more time than a dashboard
# query. The client-side limit is raised with it, or the pool's would cancel the statement first.
_REFRESH_STATEMENT_TIMEOUT_S = 300
_REFRESH_STATEMENT_TIMEOUT = f"SET LOCAL statement_timeout = '{_REFRESH_STATEMENT_TIMEOUT_S}s'"
_REFRESH_CLIENT_TIMEOUT_S = _REFRESH_STATEMENT_TIMEOUT_S + CLIENT_TIMEOUT_MARGIN_S

# A counter reading that adds more than this to a column counts as 0. No real line count or
# active time (in ms) comes near it, and it keeps every sum of the rollups and the dashboards
# far inside bigint's range, whatever a client sends.
_MAX_COUNTER = 10**9

# Client text the recompute reads from attrs or usage[] never becomes a key or an indexed value when
# it is longer than this: it is skipped ('' = unknown), never cut. A user_email or story_id longer
# than this is no candidate (both columns are indexed). It is the length ingest cuts its own typed
# key columns to, so one bound holds for every key.
_MAX_KEY_BYTES = MAX_KEY_BYTES


def _bounded(value: str) -> str:
    """`value` (a SQL text expression) when it fits a key column, else NULL."""
    return f"CASE WHEN octet_length({value}) <= {_MAX_KEY_BYTES} THEN {value} END"


_INT32_MAX = 2**31 - 1
_INT64_MAX = 2**63 - 1


def _fits(value: str, bits: int = 32) -> str:
    """`value` when it fits a signed integer column of `bits` bits, else NULL (never class 22)."""
    top = _INT32_MAX if bits == 32 else _INT64_MAX
    return f"CASE WHEN {value} BETWEEN {-top - 1} AND {top} THEN {value} END"


# A client number is read as text and cast to numeric, which holds at most 16,383 digits after the
# point and raises on more. No real count or duration has a fraction near this bound.
_MAX_FRACTION_DIGITS = 30


def _whole_number(value: str, digits: int) -> str:
    """The integer part of `value` (a SQL text expression) as bigint, when it is a non-negative
    decimal number of at most `digits` integer digits; else NULL, never an error."""
    number = f"'^[0-9]{{1,{digits}}}([.][0-9]{{1,{_MAX_FRACTION_DIGITS}}})?$'"
    return f"CASE WHEN {value} ~ {number} THEN trunc({value}::numeric)::bigint END"


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _text_array(values: tuple[str, ...]) -> str:
    """A SQL array of code constants (never input)."""
    return "ARRAY[" + ", ".join(_literal(v) for v in values) + "]::text[]"


_KEYS = "_cli_rollup_keys"
_DAY_LO = "(k.day::timestamp AT TIME ZONE 'UTC')"
_DAY_HI = "((k.day + 1)::timestamp AT TIME ZONE 'UTC')"
_LOG, _DIMS, _SPANS, _METRICS, _USAGE, _SESSION = (
    int(f)
    for f in (
        RollupFamily.LOG_FACTS,
        RollupFamily.DIMENSIONS,
        RollupFamily.SPAN_FACTS,
        RollupFamily.METRIC_FACTS,
        RollupFamily.USAGE_FACTS,
        RollupFamily.SESSION,
    )
)
_TOOL, _EXEC, _INTERACTION = int(SpanKind.TOOL), int(SpanKind.TOOL_EXECUTION), int(SpanKind.INTERACTION)
_DIM_TYPES = _text_array(DIMENSION_HOOK_TYPES)
_START_TYPES = _text_array(START_HOOK_TYPES)
_ACTIVITY_TYPES = _text_array(ACTIVITY_HOOK_TYPES)

# The stored start of a session after a dimensions recompute (`EXCLUDED.started_at` is its first start-type hook, NULL
# when it has none). A recompute sees only the raw rows still kept, so the earlier stored start normally stays
# (LEAST). The exception: a start stored from a lone session end (older rows, or a refresh that ran before the first
# prompt arrived: GitHub Copilot Chat's expired pre-warmed session, ended minutes before the chat's first prompt)
# is not a start, so the first start-type hook replaces it. Only when the stored instant is that of an end hook of the
# session and of no start-type hook of it, so a stored start whose raw rows are purged is never moved.
_STORED_START_IS_A_LONE_END = (
    "(EXISTS (SELECT 1 FROM hook_events e WHERE e.session_id = sd.session_id AND e.ts = sd.started_at "  # noqa: S608
    "AND e.event_type = 'agent.session.end') "
    "AND NOT EXISTS (SELECT 1 FROM hook_events e WHERE e.session_id = sd.session_id AND e.ts = sd.started_at "
    f"AND e.event_type = ANY({_START_TYPES})))"
)
_MERGED_START = (
    "CASE WHEN EXCLUDED.started_at IS NULL THEN sd.started_at "
    f"WHEN sd.started_at < EXCLUDED.started_at AND {_STORED_START_IS_A_LONE_END} THEN EXCLUDED.started_at "
    "ELSE LEAST(sd.started_at, EXCLUDED.started_at) END"
)


# The characters trimmed from both ends of a prompt, a session title, the session platform and the harness name
# (vocabulary.BLANK_CHARS, as a SQL string).
_BLANKS = "E' \\t\\r\\n\\u00a0'"


def _clean_prompt(expr: str) -> str:
    """SQL for a prompt without the pasted-content tags, trimmed of the blank characters at both ends."""
    return f"btrim(regexp_replace({expr}, {_literal(PASTED_CONTENT_TAG_SQL)}, '', 'g'), {_BLANKS})"


_CLEAN_PROMPT = _clean_prompt("h.prompt_body")
# The cleaned prompt is computed once per row, by the LATERAL join of the session_dims upsert (alias `c`).
_CLEANED = "c.cp"

# A prompt that may become the session's first prompt (session_dims.first_prompt). The sentinel tests read the
# cleaned prompt, so a sentinel wrapped in a paste block is skipped; the raw-prefix tests read the prompt as sent
# and the cleaned prompt, so a continuation or caveat prompt wrapped in a paste block is skipped too.
_PROMPT_OK = (
    f"{_CLEANED} <> '' AND lower({_CLEANED}) <> ALL({_text_array(SENTINEL_EXACT)})"
    + "".join(f" AND NOT starts_with({_CLEANED}, {_literal(p)})" for p in SENTINEL_PREFIX_TRIMMED)
    + "".join(
        f" AND NOT starts_with(h.prompt_body, {_literal(p)}) AND NOT starts_with({_CLEANED}, {_literal(p)})"
        for p in SENTINEL_PREFIX_RAW
    )
)


def _earliest(column: str, condition: str = "", value: str | None = None) -> str:
    """The earliest non-empty value of the column by ts, ties to the first ingested. `value` is the aggregated
    expression when it is not the column itself; the non-empty test stays on the column."""
    where = f"h.event_type = ANY({_DIM_TYPES}) AND h.{column} <> ''" + (f" AND {condition}" if condition else "")
    return f"(array_agg({value or f'h.{column}'} ORDER BY h.ts, h.ingest_seq) FILTER (WHERE {where}))[1]"


def _counter(condition: str, scale: int = 1) -> str:
    """A metric reading times `scale`, as a bigint count. The reading is bounded before it is
    scaled, so the guard itself cannot overflow; NaN compares above every number (counts as 0)."""
    return (
        f"CASE WHEN {condition} AND abs(m.value) <= {_MAX_COUNTER // scale} "
        f"THEN trunc(m.value * {scale})::bigint ELSE 0 END"
    )


_LINES_ADDED = _counter("m.type = 'added'")
_LINES_REMOVED = _counter("m.type = 'removed'")
_ACTIVE_MS_USER = _counter("m.type = 'user'", scale=1000)  # seconds to milliseconds
_ACTIVE_MS_CLI = _counter("m.type = 'cli'", scale=1000)


_EARLIEST_COLUMNS = ("repository", "branch", "repo_remote", "project_name", "developer_name", "first_prompt")


def _bound_kept(column: str, merged: str) -> str:
    """`project_name` / `jwt_email` of a bound session (owner_email set) stay as stored; others merge."""
    if column not in ("project_name", "jwt_email"):
        return merged
    return f"CASE WHEN sd.owner_email IS NOT NULL THEN sd.{column} ELSE {merged} END"


def _earliest_merged(column: str) -> str:
    """The stored earliest value unless the recompute reaches further back (see session_dims)."""
    # An empty first_prompt never replaces a stored one; the other columns are never empty strings.
    old, new = (f"sd.{column}", f"EXCLUDED.{column}")
    if column == "first_prompt":
        old, new = f"nullif({old}, '')", f"nullif({new}, '')"
    return f"CASE WHEN sd.started_at < EXCLUDED.started_at THEN coalesce({old}, {new}) ELSE coalesce({new}, {old}) END"


def _in_day(alias: str, table: str) -> str:
    return (
        f"FROM {_KEYS} k JOIN {table} {alias} ON {alias}.session_id = k.session_id "
        f"AND {alias}.ts >= {_DAY_LO} AND {alias}.ts < {_DAY_HI}"
    )


def _replace_daily(table: str, family: int, select: str) -> list[str]:
    return [
        f"DELETE FROM {table} t USING {_KEYS} k WHERE k.kinds & {family} <> 0 "
        f"AND t.day = k.day AND t.session_id = k.session_id",
        f"INSERT INTO {table} {select}",
    ]


def _utc(day: str) -> str:
    """The start of a UTC day given as a SQL date expression."""
    return f"(({day})::timestamp AT TIME ZONE 'UTC')"


def _attr_ms(alias: str, key: str) -> str:
    """A non-negative millisecond count read from `<alias>.attrs`, as bigint. Anything else (text, a
    negative or implausible number, a missing key) is NULL, never an error: the bound keeps every sum
    of it far inside bigint's range, as _MAX_COUNTER does for the counters."""
    return _whole_number(f"({alias}.attrs->>{_literal(key)})", len(str(_MAX_COUNTER)) - 1)


# Requests of the claimed keys with bit 1 or 16, one row each, for cost_daily and the
# session_usage tables. Transaction-scoped like _KEYS: rows vanish at commit or rollback.
#   req_kind   matched     a transcript request paired with its OTel record (either tier)
#              transcript  a transcript request without an OTel counterpart
#              service     an unmatched OTel request on a day with plugin data
#              otel_only   an OTel request on a day without plugin data
# Key columns hold their final value per kind ('' = unknown, never NULL): `model` and the scope
# columns as session_usage takes them, `model_name`/`user_email`/`query_source` as
# cost_daily takes them on a plugin day. On an OTel-only day cost_daily keeps its original grain and
# does not use the scope columns. Measures stay NULL when unknown; tokens come from one source only.
_REQUESTS = "_cli_requests"
_CREATE_REQUESTS = (
    f"CREATE TEMP TABLE IF NOT EXISTS {_REQUESTS} (day date, hour timestamptz, ts timestamptz, session_id text, "
    "req_kind text, model text, model_name text, user_email text, query_source text, speed text, inference_geo text, "
    "service_tier text, scope_kind text, scope_name text, agent_id text, agent_type text, input_tokens bigint, "
    "output_tokens bigint, cache_read_tokens bigint, cache_creation_tokens bigint, cache_5m bigint, cache_1h bigint, "
    "thinking_tokens bigint, web_search_requests int, web_fetch_requests int, cost_usd float8, duration_ms bigint, "
    "ttft_ms bigint) ON COMMIT DELETE ROWS"
)
# Two records of one request paired by fingerprint are at most this far apart; a day is widened by
# it on both sides for that tier.
_MATCH = "interval '5 seconds'"
# The tier for leftover partial transcript requests (a streaming snapshot, its output a placeholder)
# looks this far either side of the request's time, within one UTC day: the OTel record of a streaming
# response can be stamped well after the last transcript line, and input and cache totals are not required.
_MATCH_PARTIAL = "interval '30 seconds'"
# The identifier tier pairs a transcript request and an OTel record across midnight when both lie
# within this reach of it, so the candidate sets of both reach this far past the day's edges. The
# rows of one transcript request are read this far past those, so a request whose rows straddle an
# edge is still grouped whole and never counted on two days. The same reach as a usage_requests row
# and an api_request with a request_id mark the neighbouring day with (dirty.py).
_GROUP_REACH = f"interval '{int(USAGE_REQUEST_REACH.total_seconds())} seconds'"
_TRANSCRIPT_CACHE_WRITE = (
    "CASE WHEN a.cache_5m IS NULL AND a.cache_1h IS NULL THEN NULL "
    "ELSE coalesce(a.cache_5m, 0) + coalesce(a.cache_1h, 0) END"
)
# A request without a stop_reason that is not an is_api_error one is a partial transcript snapshot of
# a streaming response, so a matched one takes the larger of the transcript and the OTel output.
_MATCHED_OUTPUT = "CASE WHEN a.partial THEN greatest(a.output_tokens, b.output_tokens) ELSE a.output_tokens END"
_TRANSCRIPT_CACHE = f"{_TRANSCRIPT_CACHE_WRITE}, a.cache_5m, a.cache_1h"
# A matched request whose transcript has no 5m / 1h split takes the OTel record's cache write and split
# whole, never one column from each source.
_NO_TRANSCRIPT_SPLIT = "a.cache_5m IS NULL AND a.cache_1h IS NULL"
_MATCHED_CACHE = ", ".join(
    f"CASE WHEN {_NO_TRANSCRIPT_SPLIT} THEN b.{otel} ELSE {transcript} END"
    for otel, transcript in (
        ("cache_creation_tokens", _TRANSCRIPT_CACHE_WRITE),
        ("cache_5m", "a.cache_5m"),
        ("cache_1h", "a.cache_1h"),
    )
)


def _transcript_columns(output: str, cache: str) -> str:
    """The columns a transcript request contributes to a row, `output` being the output-tokens expression and
    `cache` the cache-write total, 5m and 1h expressions."""
    return (
        "coalesce(a.speed, ''), coalesce(a.inference_geo, ''), coalesce(a.service_tier, ''), "
        "coalesce(a.scope_kind, ''), coalesce(a.scope_name, ''), coalesce(a.agent_id, ''), "
        f"coalesce(a.agent_type, ''), a.input_tokens, {output}, a.cache_read_tokens, {cache}, "
        "a.thinking_tokens, a.web_search_requests, a.web_fetch_requests"
    )


_T_ORDER = (
    "ts, request_id, message_id, model_raw, model, input_tokens, output_tokens, cache_read_tokens, cache_5m, "
    "cache_1h, thinking_tokens, web_search_requests, web_fetch_requests, user_email, speed, inference_geo, "
    "service_tier, scope_kind, scope_name, agent_id, agent_type, row_key"
)

# Key text read from an OTel record's attrs (the typed columns are bounded at ingest).
_OTEL_SPEED = _bounded("l.attrs->>'speed'")

# What the plugin strips from a raw model name to get `model`, in its order: a vendor prefix, a
# region prefix, a date suffix, two version suffixes. An OTel name with no transcript counterpart
# goes through the same steps, so a model has one `model` value whichever source named it.
_MODEL_AFFIXES = (
    "^(anthropic|bedrock|vertex)[/.]",
    "^(us|eu|apac)[.]anthropic[.]",
    "[-_][0-9]{8}$",
    "[-_]v[0-9]+[:@][0-9]+$",
    "@[0-9]+$",
)


def _normalised_model(value: str) -> str:
    """`value` (a SQL text expression, a raw model name) as the plugin normalises it: lower case,
    trimmed, without the affixes. NULL stays NULL."""
    expression = f"regexp_replace(lower({value}), '^[[:space:]]+|[[:space:]]+$', '', 'g')"
    for affix in _MODEL_AFFIXES:
        expression = f"regexp_replace({expression}, {_literal(affix)}, '')"
    return expression


def _unpaired(side: str, key: str, paired: str, hashed_cut: bool) -> str:
    """The rows of CTE `t` or `o` (alias `side`, row id `key`) that no pair of `paired` holds."""
    if hashed_cut:
        return (
            f"WHERE ({side}.day, {side}.session_id, {side}.{key}) NOT IN (SELECT day, session_id, {key} FROM {paired})"
        )
    return f"""WHERE NOT EXISTS (SELECT 1 FROM {paired} q
                            WHERE q.day = {side}.day AND q.session_id = {side}.session_id AND q.{key} = {side}.{key})"""


def _candidates(
    name: str, window: str, conditions: str, paired: str, ranking: str = "", *, hashed_cut: bool = False
) -> str:
    """The CTE `name` of fingerprint candidates among what the pairs `paired` left: same session and day,
    both records inside their day widened by 5 s and at most `window` apart, not both ids present, the raw
    model equal, plus `conditions`. `gap` is the distance in time; `ranking` adds columns to select.
    Both sides are cut to what `paired` left before the join (OFFSET 0 keeps the cut there): the join's only
    selective condition is the time window, so over a whole session-day it is quadratic in the requests it reads.
    The cut is an anti-join (it spills to disk over a rollup batch), or with `hashed_cut` a hashed NOT IN, which
    stays linear over one session's requests where the anti-join is planned as a merge on (day, session) alone,
    quadratic there; `paired` holds no NULL key, so both keep the same rows."""
    return f"""{name} AS (
    SELECT a.day, a.session_id, a.tid, b.oid, greatest(b.ts - a.ts, a.ts - b.ts) AS gap{ranking}
    FROM (SELECT x.* FROM t x
          {_unpaired("x", "tid", paired, hashed_cut)} OFFSET 0) a
    JOIN (SELECT y.* FROM o y
          {_unpaired("y", "oid", paired, hashed_cut)} OFFSET 0) b
      ON b.day = a.day AND b.session_id = a.session_id
     AND b.ts >= a.ts - {window} AND b.ts <= a.ts + {window}
    WHERE a.ts >= a.lo AND a.ts < a.hi AND b.ts >= b.lo AND b.ts < b.hi
      AND (a.request_id IS NULL OR b.request_id IS NULL)
      AND b.model = a.model_raw
      {conditions}
)"""


def _one_to_one(c: str, suffix: str, order: str = "d.gap, d.oid") -> str:
    """The CTEs `d`, `q` and `walk` (each with `suffix`) that resolve the candidates `c` one to one, each
    transcript request taking its first free record in `order`."""
    return f"""d{suffix} AS (
    SELECT {c}.*, count(*) OVER (PARTITION BY {c}.day, {c}.session_id, {c}.tid) AS t_edges,
           count(*) OVER (PARTITION BY {c}.day, {c}.session_id, {c}.oid) AS o_edges
    FROM {c}
),
-- A candidate that shares neither side is a pair as it is. The rest are paired one to one in time
-- order: each transcript request takes the nearest free record, ties to the earlier (lower oid).
q{suffix} AS (
    SELECT x.day, x.session_id, x.tid, row_number() OVER (PARTITION BY x.day, x.session_id ORDER BY x.tid) AS n
    FROM (SELECT DISTINCT day, session_id, tid FROM d{suffix} WHERE t_edges > 1 OR o_edges > 1) x
),
walk{suffix} (day, session_id, n, used, tid, oid) AS (
    SELECT DISTINCT day, session_id, 0::bigint, ARRAY[]::bigint[], NULL::bigint, NULL::bigint FROM q{suffix}
    UNION ALL
    SELECT w.day, w.session_id, w.n + 1, CASE WHEN f.oid IS NULL THEN w.used ELSE w.used || f.oid END, q.tid, f.oid
    FROM walk{suffix} w
    JOIN q{suffix} q ON q.day = w.day AND q.session_id = w.session_id AND q.n = w.n + 1
    LEFT JOIN LATERAL (
        SELECT d.oid FROM d{suffix} d
        WHERE d.day = q.day AND d.session_id = q.session_id AND d.tid = q.tid AND d.oid <> ALL (w.used)
        ORDER BY {order}
        LIMIT 1
    ) f ON true
)"""


def _resolved(suffix: str) -> str:
    """The pairs of the candidates resolved by `_one_to_one(.., suffix)`, as `day, session_id, tid, oid` rows."""
    return (
        f"SELECT day, session_id, tid, oid FROM d{suffix} WHERE t_edges = 1 AND o_edges = 1\n"
        f"    UNION ALL\n    SELECT day, session_id, tid, oid FROM walk{suffix} WHERE oid IS NOT NULL"
    )


_TIER_2_MATCH = """AND coalesce(b.input_tokens, 0) = coalesce(a.input_tokens, 0)
      AND coalesce(b.output_tokens, 0) = coalesce(a.output_tokens, 0)
      AND coalesce(b.cache_read_tokens, 0) = coalesce(a.cache_read_tokens, 0)
      AND coalesce(b.cache_creation_tokens, 0) = coalesce(a.cache_5m, 0) + coalesce(a.cache_1h, 0)"""
# Tier 3: a partial request with a positive output, the OTel output at least its own, both on one UTC
# day, a main-thread request only with a conversation record of the main thread (`repl_main_thread` or
# `sdk`, so never a `compact`, `generate_session_title` or `prompt_suggestion` side call) and a subagent
# request only with a record of a subagent (an empty query_source, e.g. Claude Desktop's, passes both ways).
_TIER_3_MATCH = """AND a.partial AND coalesce(a.output_tokens, 0) > 0
      AND coalesce(b.output_tokens, 0) >= a.output_tokens
      AND a.t_day = b.o_day
      AND CASE WHEN coalesce(a.agent_id, '') = '' THEN coalesce(b.query_source, '') IN ('', 'repl_main_thread', 'sdk')
               ELSE coalesce(b.query_source, '') = '' OR b.query_source LIKE 'agent:%' END"""
# Tier 3 preference, before the gap: the input, cache-read and cache-write totals equal, then the
# transcript's agent type equal to the OTel agent name or to the last part of an `agent:` query_source.
_TIER_3_RANKING = """,
           (coalesce(b.input_tokens, 0) = coalesce(a.input_tokens, 0)
            AND coalesce(b.cache_read_tokens, 0) = coalesce(a.cache_read_tokens, 0)
            AND coalesce(b.cache_creation_tokens, 0) = coalesce(a.cache_5m, 0) + coalesce(a.cache_1h, 0))
               AS totals_equal,
           coalesce(nullif(a.agent_type, '') IS NOT NULL
                    AND (a.agent_type = b.agent_name
                         OR (b.query_source LIKE 'agent:%' AND a.agent_type = substring(b.query_source FROM '[^:]*$'))),
                    false) AS name_match"""


# Each (day, session) key `k`'s day widened by 5 s (lo, hi: the fingerprint tier) and by 1 h (id_lo, id_hi: the
# identifier tier).
KEY_WINDOWS = (
    f"{_DAY_LO} - {_MATCH} AS lo, {_DAY_HI} + {_MATCH} AS hi, "
    f"{_DAY_LO} - {_GROUP_REACH} AS id_lo, {_DAY_HI} + {_GROUP_REACH} AS id_hi"
)


def request_pairing_ctes(*, hashed_cut: bool = False) -> str:
    """The pairing of transcript requests `t` with OTel api_request records `o` per (day, session) of the CTE `rk`
    (day, session_id, lo, hi, id_lo, id_hi, see KEY_WINDOWS), resolved as the pairs `p` (day, session_id, tid,
    oid). `o.okey` is the record's row identity. A pair is the cost rollup's when `t.t_day = t.day`. `hashed_cut`
    picks the fingerprint tiers' cut of what an earlier tier paired (see `_candidates`)."""
    return f"""-- Transcript requests: rows grouped by (session, request id or else message id, raw model),
-- the maximum of every field (never the sum; the model: its one route over a plain name, the plain name when its
-- rows name more than one route, no model when none of those rows is plain), the latest ts. A row with
-- neither id is a group of its own.
-- Those of the day widened by 1 h: only the day's own are written, the rest are pairing candidates.
tr AS (
    SELECT r.day, r.session_id, r.lo, r.hi, max(u.ts) AS ts, max(nullif(u.request_id, '')) AS request_id,
           max(nullif(u.message_id, '')) AS message_id, max(u.model_raw) AS model_raw,
           {group_model("u.model")} AS model,
           max({_bounded("u.user_email")}) AS user_email, max(u.speed) AS speed, max(u.inference_geo) AS inference_geo,
           max(u.service_tier) AS service_tier, max(u.scope_kind) AS scope_kind, max(u.scope_name) AS scope_name,
           max(u.agent_id) AS agent_id, max(u.agent_type) AS agent_type, max(u.input_tokens) AS input_tokens,
           max(u.output_tokens) AS output_tokens, max(u.cache_read_tokens) AS cache_read_tokens,
           max(u.cache_creation_5m_tokens) AS cache_5m, max(u.cache_creation_1h_tokens) AS cache_1h,
           max(u.thinking_tokens) AS thinking_tokens, max(u.web_search_requests) AS web_search_requests,
           max(u.web_fetch_requests) AS web_fetch_requests,
           (max(nullif(u.stop_reason, '')) IS NULL AND NOT coalesce(bool_or(u.is_api_error), false)) AS partial,
           max(CASE WHEN coalesce(nullif(u.request_id, ''), nullif(u.message_id, '')) IS NULL
                    THEN u.tableoid::text || u.ctid::text END) AS row_key
    FROM rk r
    JOIN usage_requests u ON u.session_id = r.session_id
     AND u.ts >= r.id_lo - {_GROUP_REACH} AND u.ts < r.id_hi + {_GROUP_REACH}
    GROUP BY r.day, r.session_id, r.lo, r.hi, r.id_lo, r.id_hi,
             coalesce(nullif(u.request_id, ''), nullif(u.message_id, '')), coalesce(u.model_raw, ''),
             CASE WHEN coalesce(nullif(u.request_id, ''), nullif(u.message_id, '')) IS NULL
                  THEN u.tableoid::text || u.ctid::text END
    HAVING max(u.ts) >= r.id_lo AND max(u.ts) < r.id_hi
),
-- `tid` orders them by time, then by every stored field: pairing never depends on row order.
t AS (
    SELECT tr.*, (tr.ts AT TIME ZONE 'UTC')::date AS t_day,
           row_number() OVER (PARTITION BY tr.day, tr.session_id ORDER BY {_T_ORDER}) AS tid
    FROM tr
),
-- OTel requests of the day widened by 1 h; `oid` orders them by time, then by every stored column.
o AS (
    SELECT r.day, r.session_id, r.lo, r.hi, l.ts, (l.ts AT TIME ZONE 'UTC')::date AS o_day,
           nullif(l.request_id, '') AS request_id, l.model, l.user_email,
           l.query_source, l.input_tokens, l.output_tokens, l.cache_read_tokens, l.cache_creation_tokens, l.cost_usd,
           CASE WHEN {_OTEL_SPEED} = 'normal' THEN 'standard' ELSE nullif({_OTEL_SPEED}, '') END AS speed,
           nullif({_bounded("l.attrs->>'agent.name'")}, '') AS agent_name,
           {_attr_ms("l", "duration_ms")} AS duration_ms, {_attr_ms("l", "ttft_ms")} AS ttft_ms,
           {_attr_ms("l", "cache_creation_5m_tokens")} AS cache_5m,
           {_attr_ms("l", "cache_creation_1h_tokens")} AS cache_1h,
           row_number() OVER (
               PARTITION BY r.day, r.session_id
               ORDER BY l.ts, l.request_id, l.model, l.user_email, l.query_source, l.input_tokens, l.output_tokens,
                        l.cache_read_tokens, l.cache_creation_tokens, l.cost_usd, l.prompt_id, l.attrs::text,
                        l.tableoid, l.ctid
           ) AS oid,
           l.tableoid::text || l.ctid::text AS okey
    FROM rk r
    JOIN log_events l ON l.session_id = r.session_id AND l.ts >= r.id_lo AND l.ts < r.id_hi
    WHERE l.event_kind = {int(EventKind.API_REQUEST)}
),
-- Tier 1: equal non-empty request ids, the n-th transcript request with the n-th OTel record, each
-- within 1 h of the other one's day: on one day, or on both sides of a midnight within 1 h of it. The
-- test is symmetric, so the recomputes of both days find the same pair.
t1 AS (
    SELECT a.day, a.session_id, a.tid, b.oid
    FROM (SELECT day, session_id, request_id, tid, ts, t_day,
                 row_number() OVER (PARTITION BY day, session_id, request_id ORDER BY tid) AS n
          FROM t WHERE request_id IS NOT NULL) a
    JOIN (SELECT day, session_id, request_id, oid, ts, o_day,
                 row_number() OVER (PARTITION BY day, session_id, request_id ORDER BY oid) AS n
          FROM o WHERE request_id IS NOT NULL) b USING (day, session_id, request_id, n)
    WHERE b.ts >= {_utc("a.t_day")} - {_GROUP_REACH} AND b.ts < {_utc("a.t_day + 1")} + {_GROUP_REACH}
      AND a.ts >= {_utc("b.o_day")} - {_GROUP_REACH} AND a.ts < {_utc("b.o_day + 1")} + {_GROUP_REACH}
),
-- Tier 2 candidates among what tier 1 left, both within the day widened by 5 s: not both ids present,
-- the raw model, input, output, cache-read and cache-write totals equal, at most 5 s apart.
{_candidates("c", _MATCH, _TIER_2_MATCH, "t1", hashed_cut=hashed_cut)},
{_one_to_one("c", "")},
p2 AS (
    SELECT day, session_id, tid, oid FROM t1
    UNION ALL
    {_resolved("")}
),
-- Tier 3 candidates among what tiers 1 and 2 left, for a partial transcript request with a positive
-- output only (its output is a placeholder, so its input and cache totals need not equal the OTel
-- record's, as in Claude Desktop): not both ids present, the raw model equal, the OTel output at least
-- its own, at most 30 s apart, on one UTC day, of the same class (main thread or subagent). Resolved one
-- to one like tier 2, the first free record by: totals equal, agent name equal, nearest.
{_candidates("c3", _MATCH_PARTIAL, _TIER_3_MATCH, "p2", _TIER_3_RANKING, hashed_cut=hashed_cut)},
{_one_to_one("c3", "3", "d.totals_equal DESC, d.name_match DESC, d.gap, d.oid")},
p AS (
    SELECT day, session_id, tid, oid FROM p2
    UNION ALL
    {_resolved("3")}
)"""


# The rollup's pairing over a batch of keys.
REQUEST_PAIRING_CTES = request_pairing_ctes()


_BUILD_REQUESTS = f"""INSERT INTO {_REQUESTS} (day, hour, ts, session_id, req_kind, model, model_name, user_email,
    query_source, speed, inference_geo, service_tier, scope_kind, scope_name, agent_id, agent_type, input_tokens,
    output_tokens, cache_read_tokens, cache_creation_tokens, cache_5m, cache_1h, thinking_tokens,
    web_search_requests, web_fetch_requests, cost_usd, duration_ms, ttft_ms)
WITH RECURSIVE
-- Each key's day windows (see KEY_WINDOWS); `plugin`: the session has usage_requests rows in the day widened by
-- 5 s (per day).
rk AS (
    SELECT w.day, w.session_id, w.lo, w.hi, w.id_lo, w.id_hi,
           EXISTS (SELECT 1 FROM usage_requests u WHERE u.session_id = w.session_id AND u.ts >= w.lo AND u.ts < w.hi)
               AS plugin
    FROM (SELECT k.day, k.session_id, {KEY_WINDOWS}
          FROM {_KEYS} k WHERE k.kinds & {_LOG | _USAGE} <> 0) w
),
{REQUEST_PAIRING_CTES}
-- A matched request takes the day and hour of its transcript time, wherever its OTel record lies.
-- `model_name` of a transcript request (matched or not) is its route when it ran on one, else the OTel
-- name (matched) or model_raw (transcript-only).
SELECT a.day, date_trunc('hour', a.ts, 'UTC'), a.ts, a.session_id, 'matched', coalesce(a.model, ''),
       {routed_model_name("coalesce(b.model, '')")}, coalesce(b.user_email, ''), coalesce(b.query_source, ''),
       {_transcript_columns(_MATCHED_OUTPUT, _MATCHED_CACHE)},
       b.cost_usd, b.duration_ms, b.ttft_ms
FROM p
JOIN t a ON a.day = p.day AND a.session_id = p.session_id AND a.tid = p.tid
JOIN o b ON b.day = p.day AND b.session_id = p.session_id AND b.oid = p.oid
WHERE a.t_day = a.day
UNION ALL
SELECT a.day, date_trunc('hour', a.ts, 'UTC'), a.ts, a.session_id, 'transcript', coalesce(a.model, ''),
       {routed_model_name("coalesce(a.model_raw, '')")}, coalesce(a.user_email, ''), '',
       {_transcript_columns('a.output_tokens', _TRANSCRIPT_CACHE)},
       NULL, NULL, NULL
FROM t a
WHERE a.t_day = a.day
  AND NOT EXISTS (SELECT 1 FROM p WHERE p.day = a.day AND p.session_id = a.session_id AND p.tid = a.tid)
UNION ALL
-- An unmatched OTel record of the day: a service request when the day has plugin data, else an
-- OTel-only request, named after its agent when it carries `agent.name`. A record paired with a
-- transcript request of the neighbour day is in `p` and is written on that day only. `model` is the
-- OTel name normalised as the plugin does it; `model_name` keeps the name as OTel sent it.
SELECT b.day, date_trunc('hour', b.ts, 'UTC'), b.ts, b.session_id,
       CASE WHEN r.plugin THEN 'service' ELSE 'otel_only' END,
       coalesce({_normalised_model("b.model")}, ''), coalesce(b.model, ''), coalesce(b.user_email, ''),
       coalesce(b.query_source, ''),
       coalesce(b.speed, ''), '', '',
       CASE WHEN r.plugin THEN 'service' WHEN b.agent_name IS NOT NULL THEN 'agent' ELSE '' END,
       CASE WHEN r.plugin THEN coalesce(b.query_source, '') ELSE coalesce(b.agent_name, '') END,
       '', '', b.input_tokens, b.output_tokens, b.cache_read_tokens, b.cache_creation_tokens, b.cache_5m, b.cache_1h,
       NULL, NULL, NULL, b.cost_usd, b.duration_ms, b.ttft_ms
FROM o b
JOIN rk r ON r.day = b.day AND r.session_id = b.session_id
WHERE b.o_day = b.day
  AND NOT EXISTS (SELECT 1 FROM p WHERE p.day = b.day AND p.session_id = b.session_id AND p.oid = b.oid)"""


def _json_count(element: str, key: str, digits: int) -> str:
    """A non-negative count of at most `digits` digits read from the jsonb object `element`, as bigint.
    Anything else (text, a negative number, a missing key, a non-object) is NULL, never an error; the
    bound keeps every sum of it far inside its column's range."""
    return _whole_number(f"({element}->>{_literal(key)})", digits)


def _totals_count(key: str) -> str:
    """A token count of a usage[] row of agent.subagent.usage (bigint columns)."""
    return _json_count("e.item", key, 12)


def _totals_calls(key: str) -> str:
    """A call count of a usage[] row of agent.subagent.usage (int columns)."""
    return _json_count("e.item", key, 6)


_SUBAGENT_TOTALS_EVENT = _literal("agent.subagent.usage")
_TOTALS_ATTRS = "jsonb_build_object('token_source', 'subagent_usage')"


def _otel_usage_exists(session_id: str) -> str:
    """NOT EXISTS over session_usage rows built from OTel records (attrs.otel_requests), on any day and
    for any agent: raw log_events retention may have purged the api_request rows, while these rows stay
    for session retention."""
    return (
        f"NOT EXISTS (SELECT 1 FROM session_usage su2 WHERE su2.session_id = {session_id} "
        "AND su2.attrs ? 'otel_requests')"
    )


def _totals_are_a_source(session_id: str, agent_id: str) -> str:
    """A subagent's totals are a token source only when the session has no usage_requests of
    that agent and no OTel api_request, both on any day. Otherwise they would count requests twice.

    Nor when session_usage holds rows of the agent built from its requests: raw retention may have
    purged the requests, while those rows stay for session retention.

    Nor when the session has session_usage rows built from OTel records (attrs.otel_requests), on any
    day and for any agent: raw log_events retention may have purged the api_request rows."""
    return (
        f"NOT EXISTS (SELECT 1 FROM usage_requests u WHERE u.session_id = {session_id} "
        f"AND coalesce(u.agent_id, '') = {agent_id}) "
        f"AND NOT EXISTS (SELECT 1 FROM log_events l WHERE l.session_id = {session_id} "
        f"AND l.event_kind = {int(EventKind.API_REQUEST)}) "
        f"AND NOT EXISTS (SELECT 1 FROM session_usage su WHERE su.session_id = {session_id} "
        f"AND su.agent_id = {agent_id} AND coalesce(su.attrs->>'token_source', '') <> 'subagent_usage') "
        f"AND {_otel_usage_exists(session_id)}"
    )


def _has_totals(attrs: str) -> str:
    """The event carries totals: its `usage` is an array with at least one object. An event without
    them is no totals event, so it never replaces the rows written from an earlier one."""
    return (
        f"EXISTS (SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof({attrs}->'usage') = 'array' "
        f"THEN {attrs}->'usage' END) i (item) WHERE jsonb_typeof(i.item) = 'object')"
    )


def _latest_totals_day(session_id: str, agent_id: str) -> str:
    """The UTC day of the agent's latest agent.subagent.usage event with totals (NULL when none is kept)."""
    return (
        f"(SELECT (h.ts AT TIME ZONE 'UTC')::date FROM hook_events h WHERE h.session_id = {session_id} "
        f"AND h.event_type = {_SUBAGENT_TOTALS_EVENT} AND coalesce(h.agent_id, '') = {agent_id} "
        f"AND {_has_totals('h.attrs')} "
        "ORDER BY h.ts DESC, h.ingest_seq DESC LIMIT 1)"
    )


# The usage[] rows of each agent's latest agent.subagent.usage event with totals (one event per agent,
# so a re-sent event is counted once), for the key of the event's own day, when they are a token source.
# Key text of a usage[] row is bounded; an agent id too long for a key column is no subagent (as in
# subagent_invocations), so its totals are skipped.
_TOTALS_ROWS = f"""SELECT k.session_id, k.day, {_bounded("e.item->>'model'")}, {_bounded("e.item->>'speed'")},
           {_bounded("e.item->>'inference_geo'")}, {_bounded("e.item->>'scope_kind'")},
           {_bounded("e.item->>'scope_name'")}, v.agent_id,
           {_totals_count("input_tokens")}, {_totals_count("cache_creation_5m_tokens")},
           {_totals_count("cache_creation_1h_tokens")}, {_totals_count("cache_read_tokens")},
           {_totals_count("output_tokens")}, {_totals_calls("api_calls")}, NULL::float8,
           CASE WHEN {_totals_count("cache_creation_5m_tokens")} IS NULL
                 AND {_totals_count("cache_creation_1h_tokens")} IS NULL THEN NULL
                ELSE coalesce({_totals_count("cache_creation_5m_tokens")}, 0)
                     + coalesce({_totals_count("cache_creation_1h_tokens")}, 0) END,
           {_totals_count("thinking_tokens")}, {_totals_calls("web_search_requests")},
           {_totals_calls("web_fetch_requests")}, NULL::bigint, NULL::bigint, true, 0
    FROM (
        SELECT DISTINCT ON (h.session_id, coalesce(h.agent_id, '')) h.session_id, coalesce(h.agent_id, '') AS agent_id,
               h.ts, h.attrs
        FROM (SELECT DISTINCT session_id FROM {_KEYS} WHERE kinds & {_USAGE} <> 0) s
        JOIN hook_events h ON h.session_id = s.session_id AND h.event_type = {_SUBAGENT_TOTALS_EVENT}
         AND octet_length(coalesce(h.agent_id, '')) <= {_MAX_KEY_BYTES}
        WHERE {_has_totals("h.attrs")}
        ORDER BY h.session_id, coalesce(h.agent_id, ''), h.ts DESC, h.ingest_seq DESC
    ) v
    JOIN {_KEYS} k ON k.session_id = v.session_id AND v.ts >= {_DAY_LO} AND v.ts < {_DAY_HI}
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(v.attrs->'usage') = 'array' THEN v.attrs->'usage' END
    ) AS e(item)
    WHERE k.kinds & {_USAGE} <> 0 AND jsonb_typeof(e.item) = 'object'
      AND {_totals_are_a_source("v.session_id", "v.agent_id")}"""

# The stored day costs of the session_usage rows a recompute is about to replace (EPMCDME-17196, Stage B): the usage
# keys' own days and the subagent totals rows of their sessions on any day. The rebuild INSERT joins them back, so a
# row whose six price token columns come out unchanged keeps its cost and status. Transaction-scoped like _KEYS.
_USAGE_OLD = "_cli_session_usage_old"
_USAGE_KEY_COLUMNS = SESSION_USAGE_KEY_COLUMNS  # one list with the day pass (cost_row_sql), pinned to the migration
_CREATE_USAGE_OLD = (
    f"CREATE TEMP TABLE IF NOT EXISTS {_USAGE_OLD} (session_id text, day date, model text, speed text, "
    "inference_geo text, scope_kind text, scope_name text, agent_id text, "
    + ", ".join(f"{c} bigint" for c in PRICE_TOKEN_COLUMNS)
    + ", priced_cost_usd numeric(20, 9), price_status text, priced_cache_read_cost_usd numeric(20, 9), "
    f"PRIMARY KEY ({', '.join(_USAGE_KEY_COLUMNS)})) ON COMMIT DELETE ROWS"
)
_OLD_COLUMNS = (
    *_USAGE_KEY_COLUMNS,
    *PRICE_TOKEN_COLUMNS,
    "priced_cost_usd",
    "price_status",
    "priced_cache_read_cost_usd",
)
_COPY_USAGE_OLD = f"""INSERT INTO {_USAGE_OLD} ({", ".join(_OLD_COLUMNS)})
    SELECT {", ".join(f"u.{c}" for c in _OLD_COLUMNS)}
    FROM session_usage u
    WHERE u.session_id IN (SELECT session_id FROM {_KEYS} WHERE kinds & {_USAGE} <> 0)
      AND (EXISTS (SELECT 1 FROM {_KEYS} k
                   WHERE k.session_id = u.session_id AND k.day = u.day AND k.kinds & {_USAGE} <> 0)
           OR u.attrs->>'token_source' = 'subagent_usage')"""
_USAGE_COLUMNS = (
    *_USAGE_KEY_COLUMNS,
    "input_tokens",
    "cache_creation_5m_tokens",
    "cache_creation_1h_tokens",
    "cache_read_tokens",
    "output_tokens",
    "api_calls",
    "source_cost_usd",
    "cache_creation_tokens",
    "thinking_tokens",
    "web_search_requests",
    "web_fetch_requests",
    "api_duration_ms",
    "ttft_ms_sum",
    "attrs",
)
# The key columns are all NOT NULL (the primary key; the rebuild stores an unknown value as ''), so they join with a
# plain `=`: `IS NOT DISTINCT FROM` is neither hashable nor mergeable and would turn this join into a nested loop over
# the whole batch. The token columns are nullable, hence null-safe. A test pins the key list to the migration.
_KEEP_OLD_COST = " AND ".join(
    [f"o.{c} = a.{c}" for c in _USAGE_KEY_COLUMNS] + [f"o.{c} IS NOT DISTINCT FROM a.{c}" for c in PRICE_TOKEN_COLUMNS]
)

# session_usage, per (day, session): the key day's rows are replaced from the
# requests, plus the subagent totals that are a token source. `api_calls` counts request groups, or
# takes usage[].api_calls; thinking_tokens is part of output_tokens and is never added to it. A sum
# that does not fit its int column (api_calls, the two web request counts) is NULL, never an error.
_SESSION_USAGE = [
    # First: the old costs, before either DELETE below removes the rows that carry them.
    _COPY_USAGE_OLD,
    # Totals rows that are no longer a token source, or whose agent's latest event with totals lies on
    # another day, are deleted on whatever day they are; nothing is ever inserted on another day.
    f"""DELETE FROM session_usage t USING (SELECT DISTINCT session_id FROM {_KEYS} WHERE kinds & {_USAGE} <> 0) k
    WHERE t.session_id = k.session_id AND t.attrs->>'token_source' = 'subagent_usage'
      AND (NOT ({_totals_are_a_source("t.session_id", "t.agent_id")})
           OR t.day <> {_latest_totals_day("t.session_id", "t.agent_id")})""",
    *_replace_daily(
        "session_usage",
        _USAGE,
        f"""({", ".join(_USAGE_COLUMNS)}, priced_cost_usd, price_status, priced_cache_read_cost_usd)
        SELECT {", ".join(f"a.{c}" for c in _USAGE_COLUMNS)}, o.priced_cost_usd, o.price_status,
               o.priced_cache_read_cost_usd
        FROM (
        SELECT x.session_id, x.day, coalesce(x.model, ''), coalesce(x.speed, ''), coalesce(x.inference_geo, ''),
               coalesce(x.scope_kind, ''), coalesce(x.scope_name, ''), coalesce(x.agent_id, ''),
               sum(x.input_tokens), sum(x.cache_5m), sum(x.cache_1h), sum(x.cache_read_tokens), sum(x.output_tokens),
               {_fits("sum(x.api_calls)")},
               -- numeric: an exact sum, the same in whatever order the rows are scanned
               sum(x.cost_usd::numeric)::float8,
               sum(x.cache_creation_tokens), sum(x.thinking_tokens), {_fits("sum(x.web_search_requests)")},
               {_fits("sum(x.web_fetch_requests)")}, sum(x.duration_ms), sum(x.ttft_ms),
               CASE WHEN bool_and(x.totals) THEN {_TOTALS_ATTRS}
                    WHEN sum(x.otel) > 0 THEN jsonb_build_object('otel_requests', sum(x.otel)) END
        FROM (
            SELECT r.session_id, r.day, r.model, r.speed, r.inference_geo, r.scope_kind, r.scope_name, r.agent_id,
                   r.input_tokens, r.cache_5m, r.cache_1h, r.cache_read_tokens, r.output_tokens, 1 AS api_calls,
                   r.cost_usd, r.cache_creation_tokens, r.thinking_tokens, r.web_search_requests,
                   r.web_fetch_requests, r.duration_ms, r.ttft_ms, false AS totals,
                   CASE WHEN r.req_kind IN ('matched', 'service', 'otel_only') THEN 1 ELSE 0 END AS otel
            FROM {_REQUESTS} r
            JOIN {_KEYS} k ON k.day = r.day AND k.session_id = r.session_id
            WHERE k.kinds & {_USAGE} <> 0
            UNION ALL
            {_TOTALS_ROWS}
        ) x (session_id, day, model, speed, inference_geo, scope_kind, scope_name, agent_id, input_tokens, cache_5m,
             cache_1h, cache_read_tokens, output_tokens, api_calls, cost_usd, cache_creation_tokens, thinking_tokens,
             web_search_requests, web_fetch_requests, duration_ms, ttft_ms, totals, otel)
        GROUP BY x.session_id, x.day, coalesce(x.model, ''), coalesce(x.speed, ''), coalesce(x.inference_geo, ''),
                 coalesce(x.scope_kind, ''), coalesce(x.scope_name, ''), coalesce(x.agent_id, '')
        ) a ({", ".join(_USAGE_COLUMNS)})
        LEFT JOIN {_USAGE_OLD} o ON {_KEEP_OLD_COST}""",
    ),
]

# session_usage_hourly: the session's hours of the key day, rebuilt from the same
# requests by their UTC hour. It never reads session_usage, and subagent totals carry no time, so
# they get no hourly row. The hourly rows of a day sum to its request-derived daily rows. The int
# columns are bounded as in session_usage.
_SESSION_USAGE_HOURLY = [
    f"DELETE FROM session_usage_hourly t USING {_KEYS} k WHERE k.kinds & {_USAGE} <> 0 "
    f"AND t.session_id = k.session_id AND t.hour >= {_DAY_LO} AND t.hour < {_DAY_HI}",
    f"""INSERT INTO session_usage_hourly (session_id, hour, model, speed, inference_geo, service_tier, scope_kind,
                                      scope_name, agent_id, input_tokens, cache_creation_tokens,
                                      cache_creation_5m_tokens, cache_creation_1h_tokens, cache_read_tokens,
                                      output_tokens, thinking_tokens, web_search_requests, web_fetch_requests,
                                      api_calls, api_duration_ms, ttft_ms_sum, source_cost_usd)
    SELECT r.session_id, date_trunc('hour', r.ts, 'UTC'), coalesce(r.model, ''), coalesce(r.speed, ''),
           coalesce(r.inference_geo, ''), coalesce(r.service_tier, ''), coalesce(r.scope_kind, ''),
           coalesce(r.scope_name, ''), coalesce(r.agent_id, ''),
           sum(r.input_tokens), sum(r.cache_creation_tokens), sum(r.cache_5m), sum(r.cache_1h),
           sum(r.cache_read_tokens), sum(r.output_tokens), sum(r.thinking_tokens),
           {_fits("sum(r.web_search_requests)")}, {_fits("sum(r.web_fetch_requests)")}, {_fits("count(*)")},
           sum(r.duration_ms), sum(r.ttft_ms), sum(r.cost_usd::numeric)::float8
    FROM {_REQUESTS} r
    JOIN {_KEYS} k ON k.day = r.day AND k.session_id = r.session_id
    WHERE k.kinds & {_USAGE} <> 0
    GROUP BY r.session_id, date_trunc('hour', r.ts, 'UTC'), coalesce(r.model, ''), coalesce(r.speed, ''),
             coalesce(r.inference_geo, ''), coalesce(r.service_tier, ''), coalesce(r.scope_kind, ''),
             coalesce(r.scope_name, ''), coalesce(r.agent_id, '')""",
]


def _cost_key(column: str) -> str:
    """A key column of cost_daily added by the schema extension: '' on an OTel-only day (the original grain)."""
    return f"CASE WHEN r.req_kind = 'otel_only' THEN '' ELSE coalesce(r.{column}, '') END"


# cost_daily, per (day, session), from the requests of the key day. `_cli_requests` already
# holds each kind's identity: the route a transcript request ran on when it is a route of the request's own
# model, i.e. normalises to its model_raw up to a trailing date (`routed_predicate`), else the OTel model for matched
# and service requests and model_raw for transcript-only ones; sender and query source from OTel for matched and service
# requests, the transcript's sender and '' for transcript-only ones. An OTel-only day has only 'otel_only' requests,
# which are exactly the day's OTel api_request records: grouped by the original key, with the five new key columns
# '' and the 5m/1h split from the records' attributes (NULL without them). A missing cost counts as 0.
_COST_DAILY = _replace_daily(
    "cost_daily",
    _LOG,
    f"""(day, session_id, user_email, model_name, query_source, speed, inference_geo, scope_kind, scope_name,
         agent_type, cost_usd, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
         api_call_count, cache_creation_5m_tokens, cache_creation_1h_tokens)
    SELECT r.day, r.session_id, coalesce(r.user_email, ''), coalesce(r.model_name, ''),
           coalesce(r.query_source, ''), {_cost_key("speed")}, {_cost_key("inference_geo")},
           {_cost_key("scope_kind")}, {_cost_key("scope_name")}, {_cost_key("agent_type")},
           -- numeric: an exact sum, the same in whatever order the rows are scanned
           sum(coalesce(r.cost_usd, 0)::numeric)::float8,
           sum(coalesce(r.input_tokens, 0)), sum(coalesce(r.output_tokens, 0)),
           sum(coalesce(r.cache_read_tokens, 0)), sum(coalesce(r.cache_creation_tokens, 0)), count(*),
           sum(r.cache_5m), sum(r.cache_1h)
    FROM {_REQUESTS} r
    JOIN {_KEYS} k ON k.day = r.day AND k.session_id = r.session_id
    WHERE k.kinds & {_LOG} <> 0
    GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10""",
)


# ── session_dims, family SESSION ────────────────────────────────────────────────
# One row per session with any stored raw record (an OTel-only session included), upserted
# after the rollups and after DIMENSIONS, for the session of every key with bit 1, 4, 8 or 32. It
# writes only the columns of the schema extension, never started_at, last_event_at or another column
# of the initial schema, and copies none of the earliest-value merge. Every rule keeps the stored value
# when the recompute has none.
# The keys whose session the SESSION statements (and the derived update after them) recompute.
_SESSION_KEY_BITS = _LOG | _SPANS | _METRICS | _SESSION
# The keys whose recompute can change a stored sort key (`session_sort_keys`): the cost rows (_LOG, _USAGE), the
# invocation and skill-name sources (_LOG, _SPANS) and the session row (_SESSION: commands, started_at).
_SORT_KEY_BITS = _LOG | _USAGE | _SPANS | _SESSION
_SESSION_EVENT = "agent.session.start"
_ENV_EVENT = "agent.session.env"
_GIT_EVENT = "agent.git.snapshot"
_SUMMARY_EVENT = "agent.session.summary"
_USAGE_EVENT = "agent.usage.request"  # stored in usage_requests; its common fields are in its attrs
# A `price_meta` stored by a pod without the ingest validation (or before it) is picked only when its text is not
# oversized. jsonb prints a space after every `:` and `,`, so its text is longer than the compact JSON the ingest
# check measures (`price_meta.MAX_BYTES`); the bound has twice that room, so no meta the ingest accepts is dropped
# here. The prices themselves are not re-checked in SQL: the reader of the value validates it again.
_PRICE_META_MAX_TEXT = 2 * _PRICE_META_MAX_BYTES

# Latest-value columns filled from a field of the same name in the events' attrs, by the events that
# carry it. Common fields come from any event; the typed hook columns (effort, permission_mode, ...)
# are read from their columns, never from attrs.
_COMMON_TEXT = ("platform", "entrypoint", "client_version", "codemie_cli_version", "team", "environment", "space_id",
                "space_source", "session_title")  # fmt: skip
_ENV_EVENTS = (_ENV_EVENT, _SESSION_EVENT)
_ENV_TEXT = ("provider", "api_host", "configured_model", "output_style", "os", "arch", "node_version", "timezone",
             "hostname_hash")  # fmt: skip
_GIT_EVENTS = (_SESSION_EVENT, _GIT_EVENT)
_GIT_TEXT = ("git_email", "codemie_cli_email", "os_user", "git_head_start", "git_head_end")
_VALUE_KEYS = (
    *_COMMON_TEXT,
    "schema_version",
    *_ENV_TEXT,
    "plugins",
    "mcp_servers",
    *_GIT_TEXT,
    "git_commits",
    "price_meta",
)

# session_dims.attrs takes the column-less fields of these events (and the client's identity_source,
# which does not decide the rank). A field named like a column of session_dims, an envelope field or a
# key the recalculation owns is never copied into attrs.
_ATTRS_EVENTS = (_SUMMARY_EVENT, _ENV_EVENT, _GIT_EVENT)
_SESSION_DIMS_COLUMNS = (
    "session_id", "started_at", "last_event_at", "repository", "branch", "repo_remote", "project_name",
    "developer_name", "first_prompt", "jwt_email", "dev_name_max", "updated_at",
    "user_email", "identity_source", "git_email", "codemie_cli_email", "claude_account_email", "os_user",
    "platform", "ingest_source", "client_version", "codemie_cli_version", "provider", "branch_dominant", "feature_id",
    "story_id", "story_source", "primary_model", "primary_command", "delivery_framework", "ended_at", "duration_ms",
    "active_ms", "compaction_pre_tokens", "turns", "api_calls", "tool_calls", "tool_errors", "lines_added",
    "lines_removed", "files_changed", "files_written", "files_edited", "compaction_count", "commands", "skills",
    "agents", "tools", "models", "source_cost_usd",
    "title", "team", "environment", "space_id", "space_source", "entrypoint", "hostname_hash",
    "api_host", "configured_model", "effort", "output_style", "os", "arch", "node_version", "timezone",
    "permission_mode", "git_head_start", "git_head_end", "organization_id", "account_uuid", "account_id",
    "otel_user_id", "terminal_type", "sources", "attrs", "client_versions", "compactions", "plugins", "mcp_servers",
    "git_commits", "tool_results", "schema_version", "activity_started_at", "summary_ts", "session_title",
    "price_meta", "price_meta_key",
)  # fmt: skip
_NOT_ATTRS = (*_SESSION_DIMS_COLUMNS, "type", "timestamp", "session_id", "prompt_id", "event_id",
              "counters_source", "tool_counters", "summary_state", "summary_reported",
              "identity_ts", "story_ts")  # fmt: skip

# Priority pairs, highest rank first; an unlisted value ranks lowest.
_IDENTITY_RANKS = ("jwt", "git", "codemie_cli", "claude_account", "os")
_STORY_RANKS = ("explicit", "marker", "branch", "mention")
# session_attributes key -> column.
_OTEL_SESSION_COLUMNS = (
    ("organization.id", "organization_id"),
    ("user.account_uuid", "account_uuid"),
    ("user.account_id", "account_id"),
    ("user.id", "otel_user_id"),
    ("terminal.type", "terminal_type"),
)
_PLATFORM_PREFIXES = (("claude_code.", "claude-code"), ("cursor.", "cursor"))


def _rank(value: str, ranks: tuple[str, ...]) -> str:
    whens = " ".join(f"WHEN {_literal(r)} THEN {len(ranks) - i}" for i, r in enumerate(ranks))
    return f"CASE {value} {whens} ELSE 0 END"


def _ts_text(ts: str) -> str:
    """A timestamp as fixed-format UTC text: pair timestamps kept in attrs compare as text, never cast."""
    return f"""to_char({ts} AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')"""


def _is_string(value: str) -> str:
    return f"jsonb_typeof({value}) = 'string'"


def _attr_candidate(source: str, key: str) -> str:
    """The latest non-empty `key` of agent.session.start / agent.git.snapshot as an identity candidate."""
    value = f"(h.attrs->>{_literal(key)})"
    return (
        f"(SELECT {_literal(source)}, {value}, h.ts FROM hook_events h "
        f"WHERE h.session_id = k.session_id AND h.event_type = ANY({_text_array(_GIT_EVENTS)}) "
        f"AND {_is_string(f'h.attrs->{_literal(key)}')} AND {value} <> '' "
        f"AND octet_length({value}) <= {_MAX_KEY_BYTES} "
        f'ORDER BY h.ts DESC, {value} COLLATE "C" DESC LIMIT 1)'
    )


def _identity_wins(new: str = "EXCLUDED", old: str = "sd") -> str:
    """The recomputed (user_email, identity_source) replaces the stored pair: a higher rank, or the same
    rank and a later time (ties to the larger email, as the recompute picks its candidate)."""
    return (
        f"({new}.user_email IS NOT NULL AND ({old}.user_email IS NULL OR "
        f"({_rank(f'{new}.identity_source', _IDENTITY_RANKS)}, ({new}.attrs->>'identity_ts') COLLATE \"C\", "
        f'{new}.user_email COLLATE "C") > '
        f"({_rank(f'{old}.identity_source', _IDENTITY_RANKS)}, coalesce({old}.attrs->>'identity_ts', '') "
        f'COLLATE "C", {old}.user_email COLLATE "C")))'
    )


def _story_wins(new: str = "EXCLUDED", old: str = "sd") -> str:
    """As _identity_wins, for (story_id, story_source)."""
    return (
        f"({new}.story_id IS NOT NULL AND ({old}.story_id IS NULL OR "
        f"({_rank(f'{new}.story_source', _STORY_RANKS)}, ({new}.attrs->>'story_ts') COLLATE \"C\", "
        f'{new}.story_id COLLATE "C", coalesce({new}.story_source, \'\') COLLATE "C") > '
        f"({_rank(f'{old}.story_source', _STORY_RANKS)}, coalesce({old}.attrs->>'story_ts', '') COLLATE \"C\", "
        f'{old}.story_id COLLATE "C", coalesce({old}.story_source, \'\') COLLATE "C")))'
    )


# A session_title or platform of only blank characters is no value: it must not shadow an earlier real one.
_BLANK_TRIMMED = f"(e.key IN ('session_title', 'platform') AND btrim(e.value #>> '{{}}', {_BLANKS}) = '')"

# The latest non-empty value of every field the row takes from the events' attrs (by ts, then
# ingest_seq; a hook event before a usage_requests row of the same time), as one jsonb object.
_LATEST_FIELD = f"""(e.key = ANY({_text_array((*_COMMON_TEXT, "identity_source"))}) AND {_is_string("e.value")})
               OR (e.key = 'schema_version' AND jsonb_typeof(e.value) IN ('number', 'string')
                   AND (e.value #>> '{{}}') ~ '^[0-9]{{1,9}}$')
               OR (r.event_type = ANY({_text_array(_ENV_EVENTS)})
                   AND ((e.key = ANY({_text_array(_ENV_TEXT)}) AND {_is_string("e.value")})
                        OR (e.key = 'plugins' AND jsonb_typeof(e.value) = 'object')
                        OR (e.key = 'mcp_servers' AND jsonb_typeof(e.value) = 'array')))
               OR (r.event_type = ANY({_text_array(_GIT_EVENTS)})
                   AND ((e.key = ANY({_text_array(_GIT_TEXT)}) AND {_is_string("e.value")})
                        OR (e.key = 'git_commits' AND jsonb_typeof(e.value) = 'array')))
               OR (e.key = 'price_meta' AND jsonb_typeof(e.value) = 'object'
                   AND octet_length(e.value::text) <= {_PRICE_META_MAX_TEXT}
                   AND r.event_type = ANY({_text_array((_SUMMARY_EVENT, _USAGE_EVENT))}))
               OR (r.event_type = ANY({_text_array(_ATTRS_EVENTS)}) AND e.key <> ALL({_text_array(_NOT_ATTRS)}))"""

_LATEST_VALUES = f"""SELECT jsonb_object_agg(x.key, x.value) AS v
    FROM (
        SELECT DISTINCT ON (e.key) e.key, e.value
        FROM (
            SELECT h.ts, h.ingest_seq, h.event_type, h.attrs FROM hook_events h WHERE h.session_id = k.session_id
            UNION ALL
            SELECT u.ts, NULL, {_literal(_USAGE_EVENT)}, u.attrs FROM usage_requests u WHERE u.session_id = k.session_id
        ) r
        CROSS JOIN LATERAL jsonb_each(CASE WHEN jsonb_typeof(r.attrs) = 'object' THEN r.attrs END) e
        WHERE e.value NOT IN ('null'::jsonb, '""'::jsonb)
          AND NOT {_BLANK_TRIMMED}
          AND ({_LATEST_FIELD})
        ORDER BY e.key, r.ts DESC, r.ingest_seq DESC NULLS LAST, e.value::text COLLATE "C" DESC
    ) x"""


def _latest_email(alias: str, table: str) -> str:
    return (
        f"(SELECT {alias}.user_email AS email, {alias}.ts FROM {table} {alias} "
        f"WHERE {alias}.session_id = k.session_id AND {alias}.user_email <> '' "
        f'ORDER BY {alias}.ts DESC, {alias}.user_email COLLATE "C" DESC LIMIT 1)'
    )


def _jwt_candidate(alias: str, table: str) -> str:
    return (
        f"(SELECT 'jwt', {alias}.user_email, {alias}.ts FROM {table} {alias} "
        f"WHERE {alias}.session_id = k.session_id AND {alias}.user_email <> '' "
        f"AND octet_length({alias}.user_email) <= {_MAX_KEY_BYTES} "
        f'ORDER BY {alias}.ts DESC, {alias}.user_email COLLATE "C" DESC LIMIT 1)'
    )


_UNION_ALL = " UNION ALL "
_OTEL_EMAILS = _UNION_ALL.join(
    _latest_email(alias, table) for alias, table in (("l", "log_events"), ("s", "spans"), ("m", "metric_points"))
)


def _latest_typed(column: str) -> str:
    """The latest non-empty typed hook_events column of the session."""
    return (
        f"(SELECT h.{column} FROM hook_events h WHERE h.session_id = k.session_id AND h.{column} <> '' "
        f'ORDER BY h.ts DESC, h.ingest_seq DESC LIMIT 1)'
    )


def _otel_session_text(key: str) -> str:
    value = f"sa.attrs->{_literal(key)}"
    return f"CASE WHEN jsonb_typeof({value}) IN ('string', 'number') THEN nullif({value} #>> '{{}}', '') END"


_PLATFORM_FROM_NAMES = (
    "(SELECT CASE "
    + " ".join(f"WHEN starts_with(n.name, {_literal(p)}) THEN {_literal(v)}" for p, v in _PLATFORM_PREFIXES)
    + " END FROM ("
    + _UNION_ALL.join(
        f"SELECT {a}.ts, {a}.{c} AS name FROM {t} {a} WHERE {a}.session_id = k.session_id AND ("
        + " OR ".join(f"starts_with({a}.{c}, {_literal(p)})" for p, _ in _PLATFORM_PREFIXES)
        + ")"
        for a, t, c in (("s", "spans", "span_name"), ("m", "metric_points", "metric_name"))
    )
    + ') n ORDER BY n.ts DESC, n.name COLLATE "C" DESC LIMIT 1)'
)

# ── session_dims counters ───────────────────────────────────────────────────────
# The summary columns come from the latest agent.session.summary (by ts, then ingest_seq), written as a
# set when it is not older than the stored summary_ts. Without a summary they fall back to
# the rollups and the raw rows, only while summary_ts is NULL. Over a purged tail (the stored
# activity_started_at is before every raw record left) a raw-sourced fallback keeps its stored value.
# active_ms and source_cost_usd are recomputed from the rollups every time. A NULL never overwrites.
# A client value is read only when it fits its column: a count of at most 9 digits for int, 15 for bigint.
_INT_DIGITS, _BIGINT_DIGITS = 9, 15
# Booleans a client may send as JSON true/false or as a string in any case.
_ATTRS_BOOLEANS = ("is_final",)
_TOOL_END, _TOOL_ERROR = "agent.tool.end", "agent.tool.error"
_COMPACT_EVENT = "agent.session.compact"
_OTEL_COMPACTION = "compaction"  # log_events.event_name of the OTel compaction event (kind OTHER)

# Which rule the recompute applies to the stored row, inside ON CONFLICT DO UPDATE:
# the summary set, the fallback (no summary ever stored), or neither (the stored summary is newer).
_SUMMARY_WINS = "(EXCLUDED.summary_ts IS NOT NULL AND (sd.summary_ts IS NULL OR EXCLUDED.summary_ts >= sd.summary_ts))"
_FALLBACK_RUNS = "(EXCLUDED.summary_ts IS NULL AND sd.summary_ts IS NULL)"
_PURGED_TAIL = "coalesce(sd.activity_started_at < EXCLUDED.activity_started_at, false)"
# The same test inside the SELECT: the fallback sources are read only when the row will take them.
_FALLBACK_DUE = "sm.ts IS NULL AND cur.summary_ts IS NULL"


def _ms_between(later: str, earlier: str) -> str:
    return f"trunc(extract(epoch FROM ({later}) - ({earlier})) * 1000)::bigint"


def _json_typed(element: str, key: str, json_type: str) -> str:
    """`element->key` when it is of `json_type` (object, array), else NULL."""
    value = f"{element}->{_literal(key)}"
    return f"CASE WHEN jsonb_typeof({value}) = {_literal(json_type)} THEN {value} END"


def _json_text(element: str, key: str) -> str:
    return f"CASE WHEN {_is_string(f'{element}->{_literal(key)}')} THEN nullif({element}->>{_literal(key)}, '') END"


def _json_ts(element: str, key: str) -> str:
    """An ISO-8601 UTC time (`2026-09-29T11:20:05.000Z`) read from `element`, as timestamptz. Anything
    else, a date that does not exist included, is NULL, never an error: the nested CASEs keep the
    order of the checks, and the day is rebuilt from the first of its month, which never raises."""
    value = f"({element}->>{_literal(key)})"
    shape = (
        "'^[1-9][0-9]{3}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
        "T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]([.][0-9]{1,6})?Z$'"
    )
    day = (
        f"to_char(make_date(substr({value}, 1, 4)::int, substr({value}, 6, 2)::int, 1) "
        f"+ (substr({value}, 9, 2)::int - 1), 'YYYY-MM-DD')"
    )
    return (
        f"CASE WHEN {value} ~ {shape} THEN CASE WHEN {day} = substr({value}, 1, 10) "
        f"THEN {value}::timestamptz END END"
    )


def _booleans(attrs: str) -> str:
    """`attrs` with each of _ATTRS_BOOLEANS sent as a string ("TRUE", "false") stored as a JSON boolean."""
    for key in _ATTRS_BOOLEANS:
        text = f"lower({attrs}->>{_literal(key)})"
        attrs = (
            f"CASE WHEN jsonb_typeof({attrs}->{_literal(key)}) = 'string' AND {text} IN ('true', 'false') "
            f"THEN jsonb_set({attrs}, {_literal('{' + key + '}')}, to_jsonb({text} = 'true')) ELSE {attrs} END"
        )
    return attrs


_ANY_SPAN_KIND = f"({_TOOL}, {_EXEC}, {_INTERACTION})"

# The fallback activity range of the session: it starts at its earliest raw record of any kind (an api_request can
# precede the first hook) and ends at its latest record of real work. Lifecycle hooks, Claude Code's own startup
# records (event kind OTHER) and a built-in command typed at a reopen (`/exit`) do not extend the end. Each side is
# its own scalar subselect, so the (session_id, ts) indexes still serve min and max.
_RAW_RANGE_SOURCES = (
    ("h", "hook_events"),
    ("u", "usage_requests"),
    ("l", "log_events"),
    ("s", "spans"),
    ("m", "metric_points"),
)
# A session end is not the start of a session (see `_MERGED_START`): the start side leaves it out of the hooks.
_RAW_RANGE_START_FILTER = {"hook_events": " AND h.event_type <> 'agent.session.end'"}
_RAW_RANGE = _UNION_ALL.join(
    f"SELECT (SELECT min({a}.ts) FROM {t} {a} WHERE {a}.session_id = k.session_id"  # noqa: S608 - code constants
    f"{_RAW_RANGE_START_FILTER.get(t, '')}) AS lo, "
    f"(SELECT max({a}.ts) FROM {t} {a} WHERE {a}.session_id = k.session_id{real_work_filter(t, a)}) AS hi"
    for a, t in _RAW_RANGE_SOURCES
)

_OTEL_COMPACTIONS = f"""SELECT l.ts, 0::bigint AS seq, jsonb_strip_nulls(jsonb_build_object(
                'trigger', {_json_text("l.attrs", "trigger")},
                'pre_tokens', {_json_count("l.attrs", "pre_tokens", _BIGINT_DIGITS)},
                'post_tokens', {_json_count("l.attrs", "post_tokens", _BIGINT_DIGITS)},
                'duration_ms', {_json_count("l.attrs", "duration_ms", _BIGINT_DIGITS)})) AS e
            FROM log_events l
            WHERE l.session_id = k.session_id AND l.event_name = {_literal(_OTEL_COMPACTION)}"""
_HOOK_COMPACTIONS = f"""SELECT h.ts, h.ingest_seq, jsonb_strip_nulls(jsonb_build_object(
                'start', {_ts_text("h.ts")}, 'trigger', nullif(h.trigger, ''))) AS e
            FROM hook_events h
            WHERE h.session_id = k.session_id AND h.event_type = {_literal(_COMPACT_EVENT)}
              AND NOT EXISTS (SELECT 1 FROM log_events l WHERE l.session_id = k.session_id
                              AND l.event_name = {_literal(_OTEL_COMPACTION)})"""

# codemie-code >=0.15.9 sends agent.session.summary on every Stop, not only at SessionEnd, each one
# marked `is_final`. Missing `is_final` (an older client, or a summary shape from before this field
# existed) defaults to true: unchanged, final-wins behavior for every summary that does not say
# otherwise. Only an explicit `is_final: false` is "provisional" (EPMCDME-15584 MR !4532 review).
# _booleans() only turns a canonical "true"/"false" string into a real jsonb boolean; a malformed or
# unexpected value (anything else) passes through unchanged, so a bare ::boolean cast on it would
# raise and fail the whole session's recompute (EPMCDME-15584 MR !4532 review, CR-002) -- guard the
# cast itself instead of trusting every value under this key is castable.
_IS_FINAL_TEXT = f"lower({_booleans('sm.attrs')}->>'is_final')"
_IS_FINAL_SUMMARY = f"CASE WHEN {_IS_FINAL_TEXT} IN ('true', 'false') THEN {_IS_FINAL_TEXT}::boolean ELSE true END"
_PROVISIONAL_SUMMARY = f"sm.ts IS NOT NULL AND NOT {_IS_FINAL_SUMMARY}"

# The joins the counters read, after the stored row `cur`:
#   sm  the latest summary;  rd  the rollup-derived columns (every time);
#   fb  the fallback sources (only when due, or the latest summary is provisional); fl  file counts;
#   er  tool errors;  tl  tools.
_COUNTER_JOINS = f"""LEFT JOIN session_dims cur ON cur.session_id = k.session_id
    LEFT JOIN LATERAL (
        SELECT h.ts, h.attrs FROM hook_events h
        WHERE h.session_id = k.session_id AND h.event_type = {_literal(_SUMMARY_EVENT)}
        ORDER BY h.ts DESC, h.ingest_seq DESC LIMIT 1
    ) sm ON true
    CROSS JOIN LATERAL (
        SELECT (SELECT sum(a.active_ms_user + a.active_ms_cli) FROM active_time_daily a
                WHERE a.session_id = k.session_id) AS active_ms,
               (SELECT sum(c.cost_usd) FROM cost_daily c WHERE c.session_id = k.session_id) AS source_cost_usd
    ) rd
    LEFT JOIN LATERAL (
        SELECT r.first_ts, r.last_ts,
               (SELECT sum(t.turns) FROM turns_daily t WHERE t.session_id = k.session_id) AS turns,
               (SELECT sum(c.api_call_count) FROM cost_daily c WHERE c.session_id = k.session_id) AS api_calls,
               (SELECT sum(f.tool_calls) FROM tool_facts_daily f WHERE f.session_id = k.session_id) AS tool_calls,
               (SELECT sum(x.lines_added) FROM lines_daily x WHERE x.session_id = k.session_id) AS lines_added,
               (SELECT sum(x.lines_removed) FROM lines_daily x WHERE x.session_id = k.session_id) AS lines_removed,
               -- Models by sum(api_call_count), ties by name: the first is primary_model (rollup).
               -- Normalised names, so a model run on several routes is one entry.
               (SELECT jsonb_agg(x.model_name ORDER BY x.calls DESC, x.model_name COLLATE "C")
                FROM (SELECT {normalized_model_name("c.model_name")} AS model_name, sum(c.api_call_count) AS calls
                      FROM cost_daily c
                      WHERE c.session_id = k.session_id AND c.model_name <> ''
                      GROUP BY 1) x) AS models,
               (SELECT jsonb_object_agg(x.name, x.calls)
                FROM (SELECT i.name, sum(i.calls) AS calls FROM invocations_hourly i
                      WHERE i.session_id = k.session_id AND i.kind = 3 GROUP BY i.name) x) AS agents,
               -- Skills: kind 2 of invocations_hourly, where each skill invocation is counted once.
               (SELECT jsonb_object_agg(x.name, x.calls)
                FROM (SELECT i.name, sum(i.calls) AS calls FROM invocations_hourly i
                      WHERE i.session_id = k.session_id AND i.kind = 2 GROUP BY i.name) x) AS skills,
               -- OTel tool_result events; without them, the hook ends and errors.
               (SELECT CASE WHEN o.n > 0 THEN o.n
                            ELSE (SELECT count(*) FROM hook_events h WHERE h.session_id = k.session_id
                                  AND h.event_type IN ({_literal(_TOOL_END)}, {_literal(_TOOL_ERROR)})) END
                FROM (SELECT count(*) AS n FROM log_events l
                      WHERE l.session_id = k.session_id AND l.event_kind = {int(EventKind.TOOL_RESULT)}) o)
                   AS tool_results,
               (SELECT h.git_branch FROM hook_events h WHERE h.session_id = k.session_id AND h.git_branch <> ''
                GROUP BY h.git_branch ORDER BY count(*) DESC, max(h.ts) DESC, h.git_branch COLLATE "C" DESC
                LIMIT 1) AS branch_dominant,
               -- OTel compaction events; without them, the hook's (start and trigger only).
               (SELECT jsonb_agg(c.e ORDER BY c.ts, c.seq, c.e::text COLLATE "C") FROM (
                    {_OTEL_COMPACTIONS}
                    UNION ALL
                    {_HOOK_COMPACTIONS}
                ) c) AS compactions
        FROM (SELECT min(x.lo) AS first_ts, max(x.hi) AS last_ts FROM ({_RAW_RANGE}) x) r
        -- also computed (for fb.last_ts alone; every other fb.* column here stays unused in that
        -- case, since _summary_or already picks the summary value whenever sm.ts IS NOT NULL) when
        -- the latest summary is a non-final Stop snapshot, so ended_at/duration_ms below can take
        -- the later of it and raw activity instead of truncating at the last Stop (EPMCDME-15584
        -- MR !4532 review, note_2466282: codemie-code >=0.15.9 sends a non-final summary on every
        -- Stop, so a cancelled SessionEnd left the stored duration cut at the last Stop forever).
        WHERE ({_FALLBACK_DUE}) OR {_PROVISIONAL_SUMMARY}
    ) fb ON true
    -- Distinct paths of the session's days (the stored range reaches past a purged tail), per flag.
    LEFT JOIN LATERAL (
        SELECT CASE WHEN count(*) > 0 THEN count(*) FILTER (WHERE p.written OR p.edited) END AS files_changed,
               CASE WHEN count(*) > 0 THEN count(*) FILTER (WHERE p.written) END AS files_written,
               CASE WHEN count(*) > 0 THEN count(*) FILTER (WHERE p.edited) END AS files_edited
        FROM (SELECT f.file_path, bool_or(f.is_written) AS written, bool_or(f.is_edited) AS edited
              FROM session_files_daily f
              WHERE f.session_id = k.session_id
                AND f.day >= (least(cur.activity_started_at, fb.first_ts) AT TIME ZONE 'UTC')::date
                AND f.day <= (greatest(cur.ended_at, fb.last_ts) AT TIME ZONE 'UTC')::date
              GROUP BY f.file_path) p
        WHERE {_FALLBACK_DUE}
    ) fl ON true
    -- Failed tool calls, one per tool_use_id: execution spans with success 'false', named after their
    -- tool span; without execution spans, agent.tool.error events. Never calls - success.
    LEFT JOIN LATERAL (
        SELECT sum(g.n) AS total, jsonb_object_agg(g.name, g.n) FILTER (WHERE g.name <> '') AS by_name
        FROM (
            SELECT c.name, count(*) AS n FROM (
                SELECT max(f.name COLLATE "C") AS name FROM (
                    SELECT CASE WHEN x.tool_use_id <> '' THEN 'u' || x.tool_use_id
                                ELSE 's' || encode(x.span_id, 'hex') END AS call,
                           coalesce(nullif(x.tool_name, ''), t.tool_name, '') AS name
                    FROM spans x
                    LEFT JOIN LATERAL (
                        SELECT t.tool_name FROM spans t
                        WHERE t.session_id = k.session_id AND t.span_kind = {_TOOL}
                          AND t.tool_use_id = x.tool_use_id AND t.tool_name <> ''
                        ORDER BY t.ts, t.tool_name COLLATE "C" LIMIT 1
                    ) t ON x.tool_use_id <> ''
                    WHERE x.session_id = k.session_id AND x.span_kind = {_EXEC} AND x.success = 'false'
                    UNION ALL
                    SELECT CASE WHEN h.tool_use_id <> '' THEN 'u' || h.tool_use_id ELSE 'h' || h.ingest_seq END,
                           coalesce(h.tool_name, '')
                    FROM hook_events h
                    WHERE h.session_id = k.session_id AND h.event_type = {_literal(_TOOL_ERROR)}
                      AND NOT EXISTS (SELECT 1 FROM spans s WHERE s.session_id = k.session_id
                                      AND s.span_kind = {_EXEC})
                ) f GROUP BY f.call
            ) c GROUP BY c.name
        ) g
        WHERE {_FALLBACK_DUE}
    ) er ON true
    -- tools: calls from kind 1 of invocations_hourly, errors as above, by name.
    LEFT JOIN LATERAL (
        SELECT jsonb_object_agg(n.name, jsonb_build_object('calls', n.calls, 'errors', n.errors)) AS tools
        FROM (
            SELECT u.name, sum(u.calls) AS calls, sum(u.errors) AS errors FROM (
                SELECT i.name, i.calls::bigint AS calls, 0::bigint AS errors FROM invocations_hourly i
                WHERE i.session_id = k.session_id AND i.kind = 1
                UNION ALL
                SELECT e.key, 0, (e.value #>> '{{}}')::bigint FROM jsonb_each(er.by_name) e
            ) u GROUP BY u.name
        ) n
        WHERE {_FALLBACK_DUE}
    ) tl ON true"""

_COMPACTION_COUNT = "coalesce(jsonb_array_length(fb.compactions), 0)"
_SUMMARY_ATTRS = "sm.attrs"  # the latest summary's attrs (`sm` in _COUNTER_JOINS)
# A summary lists the route a request ran on where its transcript carries one: its models are stored under the
# normalised name, like the cost_daily fallback, deduplicated with the first position kept (the primary first);
# a non-string element is kept as is.
_SUMMARY_MODEL = "to_jsonb(" + normalized_model_name("(e.v #>> '{}')") + ")"
_SUMMARY_MODELS = (
    f"CASE WHEN jsonb_typeof({_SUMMARY_ATTRS}->'models') = 'array' THEN coalesce(("
    "SELECT jsonb_agg(x.v ORDER BY x.pos) FROM ("
    "SELECT n.v, min(n.pos) AS pos FROM ("
    f"SELECT CASE WHEN {_is_string('e.v')} THEN {_SUMMARY_MODEL} ELSE e.v END AS v, e.pos "
    f"FROM jsonb_array_elements({_SUMMARY_ATTRS}->'models') WITH ORDINALITY AS e(v, pos)"
    ") n GROUP BY n.v) x), '[]'::jsonb) END"
)
_CLIENT_VERSION = f"coalesce(lv.v->>'client_version', {_otel_session_text('app.version')})"


def _summary_or(summary: str, fallback: str) -> str:
    return f"CASE WHEN sm.ts IS NOT NULL THEN {summary} ELSE {fallback} END"


def _summary_count(key: str, digits: int = _INT_DIGITS) -> str:
    return _json_count(_SUMMARY_ATTRS, key, digits)


# ended_at/duration_ms do not use the plain summary-or-fallback rule every other counter uses: a
# provisional (non-final) summary is a lower bound, not the final word, so its ended_at is taken
# together with the raw range's own last_ts (greatest() skips either side that is NULL) instead of
# replacing it outright. A final summary (or no summary at all) keeps the existing, simpler rule
# (EPMCDME-15584 MR !4532 review, note_2466282).
_ENDED_AT = (
    f"CASE WHEN sm.ts IS NULL THEN fb.last_ts "
    f"WHEN {_IS_FINAL_SUMMARY} THEN {_json_ts(_SUMMARY_ATTRS, 'ended_at')} "
    f"ELSE greatest({_json_ts(_SUMMARY_ATTRS, 'ended_at')}, fb.last_ts) END"
)
_ACTIVITY_STARTED_AT = _summary_or(_json_ts(_SUMMARY_ATTRS, "started_at"), "fb.first_ts")
# Guarded the same way _SUBAGENT_VALUES' own duration_ms already is: clock skew between a summary's
# ended_at and fb.last_ts (or malformed client attrs) could otherwise put ended_at before
# activity_started_at and yield a negative duration (EPMCDME-15584 MR !4532 review, CR-001) --
# NULL (not a negative number) when that happens, same as the subagent precedent.
_DURATION_MS = (
    f"CASE WHEN ({_ENDED_AT}) >= ({_ACTIVITY_STARTED_AT}) THEN {_ms_between(_ENDED_AT, _ACTIVITY_STARTED_AT)} END"
)


# (column, value) of the summary columns whose fallback comes from the rollups: recomputed each time.
_COUNTERS_FROM_ROLLUPS: tuple[tuple[str, str], ...] = (
    ("turns", _summary_or(_summary_count("turns"), _fits("fb.turns"))),
    ("api_calls", _summary_or(_summary_count("api_calls"), _fits("fb.api_calls"))),
    ("tool_calls", _summary_or(_summary_count("tool_calls"), _fits("fb.tool_calls"))),
    ("lines_added", _summary_or(_summary_count("lines_added"), _fits("fb.lines_added"))),
    ("lines_removed", _summary_or(_summary_count("lines_removed"), _fits("fb.lines_removed"))),
    ("files_changed", _summary_or(_summary_count("files_changed"), _fits("fl.files_changed"))),
    ("files_written", _summary_or(_summary_count("files_written"), _fits("fl.files_written"))),
    ("files_edited", _summary_or(_summary_count("files_edited"), _fits("fl.files_edited"))),
    ("agents", _summary_or(_json_typed(_SUMMARY_ATTRS, "agents", "object"), "fb.agents")),
    ("models", _summary_or(_SUMMARY_MODELS, "fb.models")),
    ("primary_model", _summary_or(normalized_model_name(_json_text(_SUMMARY_ATTRS, "primary_model")), "fb.models->>0")),
    # No fallback source: only a summary fills them.
    ("commands", _summary_or(_json_typed(_SUMMARY_ATTRS, "commands", "array"), "NULL::jsonb")),
    ("primary_command", _summary_or(_json_text(_SUMMARY_ATTRS, "primary_command"), "NULL::text")),
    ("title", _summary_or(_json_text(_SUMMARY_ATTRS, "title"), "NULL::text")),
)
# ... and those whose fallback comes from raw rows: kept over a purged tail.
_COUNTERS_FROM_RAW: tuple[tuple[str, str], ...] = (
    ("tool_errors", _summary_or(_summary_count("tool_errors"), _fits("coalesce(er.total, 0)"))),
    ("tool_results", _summary_or(_summary_count("tool_results"), _fits("fb.tool_results"))),
    ("tools", _summary_or(_json_typed(_SUMMARY_ATTRS, "tools", "object"), "tl.tools")),
    ("skills", _summary_or(_json_typed(_SUMMARY_ATTRS, "skills", "object"), "fb.skills")),
    ("branch_dominant", _summary_or(_json_text(_SUMMARY_ATTRS, "branch_dominant"), "fb.branch_dominant")),
    ("compactions", _summary_or(_json_typed(_SUMMARY_ATTRS, "compactions", "array"), "fb.compactions")),
    ("compaction_count", _summary_or(_summary_count("compaction_count"), _COMPACTION_COUNT)),
    # OTel pre_tokens is not the transcript's: the fallback keeps it inside compactions only.
    ("compaction_pre_tokens", _summary_or(_summary_count("compaction_pre_tokens", _BIGINT_DIGITS), "NULL::bigint")),
)  # fmt: skip


# The metrics the latest summary reports validly (a count, or an object for the two maps), persisted beside its
# state in attrs: a stored counter is the summary's only for a metric listed here (an omitted field keeps the older
# stored value, which can be a fallback one). An empty map or a count of 0 is reported; a missing or malformed
# field is not.
def _valid_count_map(element: str) -> str:
    """`element` is a JSON object whose every value is a whole number of at most _INT_DIGITS digits (a name -> count
    map of agents or skills). An empty object is valid (a real zero); one bad entry makes the whole map unreported,
    never a smaller total."""
    return (
        f"(jsonb_typeof({element}) = 'object' AND NOT EXISTS (SELECT 1 FROM jsonb_each({element}) m "
        f"WHERE jsonb_typeof(m.value) <> 'number' OR m.value::text !~ '^[0-9]{{1,{_INT_DIGITS}}}$'))"
    )


_SUMMARY_REPORTED = (
    "to_jsonb(array_remove(ARRAY["
    f"CASE WHEN {_summary_count('turns')} IS NOT NULL THEN 'turns' END, "
    f"CASE WHEN {_summary_count('tool_calls')} IS NOT NULL THEN 'tool_calls' END, "
    f"CASE WHEN {_valid_count_map(f'{_SUMMARY_ATTRS}->' + _literal('agents'))} THEN 'agents' END, "
    f"CASE WHEN {_valid_count_map(f'{_SUMMARY_ATTRS}->' + _literal('skills'))} THEN 'skills' END"
    "]::text[], NULL))"
)
_COUNTER_VALUES: tuple[tuple[str, str], ...] = (
    *_COUNTERS_FROM_ROLLUPS,
    *_COUNTERS_FROM_RAW,
    ("activity_started_at", _ACTIVITY_STARTED_AT),
    ("ended_at", _ENDED_AT),
    ("duration_ms", _DURATION_MS),
    (
        "client_versions",
        _summary_or(
            _json_typed(_SUMMARY_ATTRS, "client_versions", "array"),
            f"CASE WHEN {_CLIENT_VERSION} IS NOT NULL THEN jsonb_build_array({_CLIENT_VERSION}) END",
        ),
    ),
    ("summary_ts", "sm.ts"),
    ("active_ms", _fits("rd.active_ms", 64)),
    ("source_cost_usd", "rd.source_cost_usd"),
)  # fmt: skip


# Tool counters a harvester adds subagent counts to: a fallback value includes the subagents, so a
# summary that omits the field must not inherit it. The old value is kept only when the stored row
# carries attrs.tool_counters = 'summary_only', written by a summary win under this rule: every value
# then came from a summary. Rows stored earlier have no marker even when counters_source is 'summary'
# (it can sit on fallback values), so their omitted fields become NULL and are not repaired here.
_SUMMARY_ONLY_COUNTERS = ("tool_calls", "tool_errors", "tools")
_STORED_FROM_SUMMARY = "(sd.attrs->>'tool_counters' = 'summary_only')"


# Normally preserve the stored tail after raw retention. Shrink it only when
# current raw data identifies the exact old end as a late compaction request.
_FALLBACK_END = (
    f"CASE WHEN EXCLUDED.ended_at < sd.ended_at AND NOT {_PURGED_TAIL} "
    f"AND {idle_compaction_at('sd.session_id', 'sd.ended_at')} THEN EXCLUDED.ended_at "
    "ELSE greatest(sd.ended_at, EXCLUDED.ended_at) END"
)


def _counter_set(column: str) -> str | None:
    """The merge of a counter column, or None for a column that is not one."""
    written = f"coalesce(EXCLUDED.{column}, sd.{column})"
    on_summary = written
    if column in _SUMMARY_ONLY_COUNTERS:
        on_summary = f"coalesce(EXCLUDED.{column}, CASE WHEN {_STORED_FROM_SUMMARY} THEN sd.{column} END)"
    raw = column in dict(_COUNTERS_FROM_RAW)
    if raw or column in dict(_COUNTERS_FROM_ROLLUPS):
        fallback = f"({_FALLBACK_RUNS} AND NOT {_PURGED_TAIL})" if raw else _FALLBACK_RUNS
        if on_summary == written:
            return f"{column} = CASE WHEN {_SUMMARY_WINS} OR {fallback} THEN {written} ELSE sd.{column} END"
        return (
            f"{column} = CASE WHEN {_SUMMARY_WINS} THEN {on_summary} WHEN {fallback} THEN {written} "
            f"ELSE sd.{column} END"
        )
    fallback = {
        # The tail rule: the earlier start, the later end; without a purged tail these are the new values.
        "activity_started_at": "least(sd.activity_started_at, EXCLUDED.activity_started_at)",
        "ended_at": _FALLBACK_END,
        "duration_ms": "coalesce("
        + _ms_between(_FALLBACK_END, "least(sd.activity_started_at, EXCLUDED.activity_started_at)")
        + ", sd.duration_ms)",
        # Accumulating: the stored versions plus the one found, if new.
        "client_versions": "CASE WHEN EXCLUDED.client_versions IS NULL "
        "OR coalesce(sd.client_versions @> EXCLUDED.client_versions, false) THEN sd.client_versions "
        "ELSE coalesce(sd.client_versions, '[]'::jsonb) || EXCLUDED.client_versions END",
        "summary_ts": "sd.summary_ts",
    }
    if column in fallback:
        return (
            f"{column} = CASE WHEN {_SUMMARY_WINS} THEN {written} WHEN {_FALLBACK_RUNS} THEN {fallback[column]} "
            f"ELSE sd.{column} END"
        )
    return None  # active_ms, source_cost_usd: recomputed each time, under the NULL rule


_SESSION_DIMS_VALUES: tuple[tuple[str, str], ...] = (
    ("user_email", "id.email"),
    ("identity_source", "id.source"),
    ("story_id", "st.story_id"),
    ("story_source", "st.story_source"),
    *((c, f"lv.v->>{_literal(c)}") for c in _GIT_TEXT),
    ("claude_account_email", "ca.email"),
    ("platform", f"left(nullif(btrim(coalesce(lv.v->>'platform', {_PLATFORM_FROM_NAMES}), {_BLANKS}), ''), 200)"),
    ("ingest_source", "CASE WHEN src.plugin THEN 'plugin' ELSE 'otel' END"),
    # A parent's agent.subagent.start names this session as its agent_id: its work belongs to the parent.
    (
        "is_subagent",
        f"EXISTS (SELECT 1 FROM hook_events sh WHERE sh.agent_id = k.session_id AND {names_subagent_session('sh')})",
    ),
    ("client_version", f"coalesce(lv.v->>'client_version', {_otel_session_text('app.version')})"),
    ("entrypoint", f"coalesce(lv.v->>'entrypoint', {_otel_session_text('app.entrypoint')})"),
    ("session_title", f"left(nullif(btrim(lv.v->>'session_title', {_BLANKS}), ''), 200)"),
    *(
        (c, f"lv.v->>{_literal(c)}")
        for c in _COMMON_TEXT
        if c not in ("platform", "client_version", "entrypoint", "session_title")
    ),
    ("schema_version", "(lv.v->>'schema_version')::int"),
    *((c, f"lv.v->>{_literal(c)}") for c in _ENV_TEXT),
    ("plugins", "lv.v->'plugins'"),
    ("mcp_servers", "lv.v->'mcp_servers'"),
    ("git_commits", "lv.v->'git_commits'"),
    ("price_meta", "lv.v->'price_meta'"),
    # The version of the stored prices: only the models' prices count, not source_date. jsonb prints sorted keys and
    # normalised numbers, so equal prices give an equal key. Written with the meta it comes from; NULL without one.
    # A meta without `models` is a meta with no prices (`{}`), so it still gets a key of its own: a NULL would never
    # overwrite the key of the meta it replaced.
    (
        "price_meta_key",
        "CASE WHEN jsonb_exists(lv.v, 'price_meta') "
        "THEN left(md5(coalesce(lv.v->'price_meta'->'models', '{}'::jsonb)::text), 16) END",
    ),
    ("effort", _latest_typed("effort")),
    ("permission_mode", _latest_typed("permission_mode")),
    *((c, _otel_session_text(k)) for k, c in _OTEL_SESSION_COLUMNS),
    (
        "sources",
        "(SELECT jsonb_agg(x.v ORDER BY x.v COLLATE \"C\") FROM "
        "(VALUES ('otel', src.otel), ('plugin', src.plugin)) x (v, present) WHERE x.present)",
    ),
    (
        "attrs",
        f"nullif(coalesce({_booleans(f'(lv.v - {_text_array(_VALUE_KEYS)})')}, '{{}}'::jsonb) "
        f"|| jsonb_strip_nulls(jsonb_build_object("
        f"'identity_ts', {_ts_text('id.ts')}, 'story_ts', {_ts_text('st.ts')}, "
        "'counters_source', CASE WHEN sm.ts IS NOT NULL THEN 'summary' "
        "WHEN cur.summary_ts IS NULL THEN 'fallback' END, "
        "'tool_counters', CASE WHEN sm.ts IS NOT NULL THEN 'summary_only' END, "
        f"'summary_state', CASE WHEN sm.ts IS NOT NULL THEN CASE WHEN {_IS_FINAL_SUMMARY} THEN 'final' "
        "ELSE 'provisional' END END, "
        f"'summary_reported', CASE WHEN sm.ts IS NOT NULL THEN {_SUMMARY_REPORTED} END"
        ")), '{}'::jsonb)",
    ),
)


def _session_dims_set(column: str) -> str:
    """The merge of one SESSION column into the stored row; a NULL never overwrites."""
    counter = _counter_set(column)
    if counter is not None:
        return counter
    if column in ("user_email", "identity_source"):
        return f"{column} = CASE WHEN {_identity_wins()} THEN EXCLUDED.{column} ELSE sd.{column} END"
    if column in ("story_id", "story_source"):
        return f"{column} = CASE WHEN {_story_wins()} THEN EXCLUDED.{column} ELSE sd.{column} END"
    if column == "ingest_source":
        return (
            "ingest_source = CASE WHEN 'plugin' IN (sd.ingest_source, EXCLUDED.ingest_source) THEN 'plugin' "
            "ELSE coalesce(EXCLUDED.ingest_source, sd.ingest_source) END"
        )
    if column == "is_subagent":  # sticky: a purge of the raw start event must not clear it
        return "is_subagent = coalesce(sd.is_subagent, false) OR EXCLUDED.is_subagent"
    if column == "sources":  # a union, sorted, never set by the client
        return (
            "sources = (SELECT jsonb_agg(DISTINCT x.v ORDER BY x.v) FROM (SELECT e.v COLLATE \"C\" AS v "
            "FROM jsonb_array_elements_text(coalesce(sd.sources, '[]'::jsonb) || coalesce(EXCLUDED.sources, "
            "'[]'::jsonb)) e (v)) x)"
        )
    if column == "attrs":  # key by key, newer over older, never removing a key
        return (
            "attrs = nullif(coalesce(sd.attrs, '{}'::jsonb) "
            "|| coalesce(EXCLUDED.attrs - 'identity_ts' - 'story_ts' - 'counters_source' "
            "- 'tool_counters' - 'summary_state' - 'summary_reported', '{}'::jsonb) "
            f"|| CASE WHEN {_SUMMARY_WINS} THEN jsonb_build_object('counters_source', 'summary', "
            "'tool_counters', 'summary_only', 'summary_state', EXCLUDED.attrs->'summary_state', "
            "'summary_reported', EXCLUDED.attrs->'summary_reported') "
            f"WHEN {_FALLBACK_RUNS} THEN jsonb_build_object('counters_source', 'fallback') ELSE '{{}}'::jsonb END "
            f"|| CASE WHEN {_identity_wins()} THEN jsonb_build_object('identity_ts', EXCLUDED.attrs->'identity_ts') "
            "ELSE '{}'::jsonb END "
            f"|| CASE WHEN {_story_wins()} THEN jsonb_build_object('story_ts', EXCLUDED.attrs->'story_ts') "
            "ELSE '{}'::jsonb END, '{}'::jsonb)"
        )
    return f"{column} = coalesce(EXCLUDED.{column}, sd.{column})"


_SESSION_VALUES = (*_SESSION_DIMS_VALUES, *_COUNTER_VALUES)
_SESSION_DIMS = f"""INSERT INTO session_dims AS sd ({", ".join(c for c, _ in _SESSION_VALUES)}, session_id)
    SELECT {", ".join(v for _, v in _SESSION_VALUES)}, k.session_id
    FROM (SELECT DISTINCT session_id FROM {_KEYS} WHERE kinds & {_LOG | _SPANS | _METRICS | _SESSION} <> 0
          AND session_id <> '') k
    -- Which sources hold a record of the session: `plugin` hook_events or usage_requests, `otel` the
    -- three OTel tables. A session with neither (e.g. session_attributes only) gets no row.
    CROSS JOIN LATERAL (
        SELECT EXISTS (SELECT 1 FROM hook_events h WHERE h.session_id = k.session_id)
               OR EXISTS (SELECT 1 FROM usage_requests u WHERE u.session_id = k.session_id) AS plugin,
               EXISTS (SELECT 1 FROM log_events l WHERE l.session_id = k.session_id)
               OR EXISTS (SELECT 1 FROM spans s WHERE s.session_id = k.session_id)
               OR EXISTS (SELECT 1 FROM metric_points m WHERE m.session_id = k.session_id) AS otel
    ) src
    LEFT JOIN session_attributes sa ON sa.session_id = k.session_id
    LEFT JOIN LATERAL ({_LATEST_VALUES}) lv ON true
    -- OTel user.email: claude_account_email, the latest over the three OTel tables.
    LEFT JOIN LATERAL (
        SELECT o.email, o.ts FROM (
            {_OTEL_EMAILS}
        ) o ORDER BY o.ts DESC, o.email COLLATE "C" DESC LIMIT 1
    ) ca ON true
    -- Identity: the candidate of the highest rank, then the latest, then the larger email.
    LEFT JOIN LATERAL (
        SELECT c.email, c.source, c.ts FROM (
            {_jwt_candidate("h", "hook_events")}
            UNION ALL {_jwt_candidate("u", "usage_requests")}
            UNION ALL {_attr_candidate("git", "git_email")}
            UNION ALL {_attr_candidate("codemie_cli", "codemie_cli_email")}
            UNION ALL {_attr_candidate("os", "os_user")}
            UNION ALL SELECT 'claude_account', ca.email, ca.ts
                      WHERE ca.email IS NOT NULL AND octet_length(ca.email) <= {_MAX_KEY_BYTES}
        ) c (source, email, ts)
        ORDER BY {_rank("c.source", _IDENTITY_RANKS)} DESC, c.ts DESC, c.email COLLATE "C" DESC LIMIT 1
    ) id ON true
    -- Story: the common fields story_id / story_source of any event, by rank, then the latest.
    LEFT JOIN LATERAL (
        SELECT y.story_id, y.story_source, y.ts FROM (
            SELECT r.attrs->>'story_id' AS story_id,
                   CASE WHEN {_is_string("r.attrs->'story_source'")} THEN nullif(r.attrs->>'story_source', '') END
                       AS story_source,
                   r.ts
            FROM (
                SELECT h.ts, h.attrs FROM hook_events h WHERE h.session_id = k.session_id
                UNION ALL
                SELECT u.ts, u.attrs FROM usage_requests u WHERE u.session_id = k.session_id
            ) r
            WHERE {_is_string("r.attrs->'story_id'")} AND r.attrs->>'story_id' <> ''
              AND octet_length(r.attrs->>'story_id') <= {_MAX_KEY_BYTES}
        ) y
        ORDER BY {_rank("y.story_source", _STORY_RANKS)} DESC, y.ts DESC, y.story_id COLLATE "C" DESC,
                 coalesce(y.story_source, '') COLLATE "C" DESC
        LIMIT 1
    ) st ON true
    {_COUNTER_JOINS}
    WHERE src.plugin OR src.otel
    ON CONFLICT (session_id) DO UPDATE SET
        {", ".join(_session_dims_set(c) for c, _ in _SESSION_VALUES)}"""

# ── subagent_invocations, family SESSION ────────────────────────────────────────────────
# One row per (session, agent_id) named by agent.subagent.usage, agent.subagent.start / stop or a
# usage_requests row; an OTel-only session has none, and no span is ever matched to a subagent. Each
# column takes the first source that has a value; the latest usage event wins (by ts, then ingest_seq,
# as session_usage picks its totals). agent_type and tool_use_id are typed hook columns.
_SUBAGENT_USAGE, _SUBAGENT_START, _SUBAGENT_STOP = "agent.subagent.usage", "agent.subagent.start", "agent.subagent.stop"
_SUBAGENT_HOOK_TYPES = (_SUBAGENT_USAGE, _SUBAGENT_START, _SUBAGENT_STOP)
# The usage event's fields that have a column here, or are envelope fields, never go into attrs;
# everything else does, the usage[] totals included (kept for reconciliation).
_SUBAGENT_COLUMN_FIELDS = (
    "agent_type", "description", "tool_use_id", "workflow_run", "worktree", "spawn_depth", "started_at", "ended_at",
    "duration_ms", "attribution", "model", "api_calls", "tool_calls", "tool_errors", "tool_results", "lines_added",
    "lines_removed", "files_changed", "tools", "skills", "commands", "compactions", "attrs",
)  # fmt: skip
_SUBAGENT_NOT_ATTRS = (*_SUBAGENT_COLUMN_FIELDS, "session_id", "agent_id", "type", "timestamp", "prompt_id", "event_id")
_SUBAGENT_COUNTS = ("tool_calls", "tool_results", "tool_errors", "lines_added", "lines_removed", "files_changed")
_SUBAGENT_USAGE_ATTRS = "ue.attrs"  # the latest usage event's attrs (`ue` in _SUBAGENT_INVOCATIONS)


def _usage_or_stop_text(key: str) -> str:
    return f"coalesce({_json_text(_SUBAGENT_USAGE_ATTRS, key)}, {_json_text('sp.attrs', key)})"


# (column, value); aliases: ue the latest usage event, ss the first start, sp the latest stop, sa the
# latest start/stop with an agent_type, ur the agent's usage_requests, tm the start and end times.
_SUBAGENT_VALUES: tuple[tuple[str, str], ...] = (
    ("agent_type", "coalesce(nullif(ue.agent_type, ''), sa.agent_type, ur.agent_type)"),
    ("description", _usage_or_stop_text("description")),
    ("tool_use_id", "coalesce(nullif(ue.tool_use_id, ''), nullif(sp.tool_use_id, ''))"),
    ("workflow_run", _usage_or_stop_text("workflow_run")),
    ("worktree", _usage_or_stop_text("worktree")),
    (
        "spawn_depth",
        f"coalesce({_json_count(_SUBAGENT_USAGE_ATTRS, 'spawn_depth', _INT_DIGITS)}, "
        f"{_json_count('sp.attrs', 'spawn_depth', _INT_DIGITS)})",
    ),
    ("started_at", "tm.started_at"),
    ("ended_at", "tm.ended_at"),
    (
        "duration_ms",
        # The computed duration only when the end is not before the start: both are client times.
        f"coalesce({_json_count(_SUBAGENT_USAGE_ATTRS, 'duration_ms', _BIGINT_DIGITS)}, "
        f"CASE WHEN tm.ended_at >= tm.started_at THEN {_ms_between('tm.ended_at', 'tm.started_at')} END)",
    ),
    ("model", f"coalesce({_json_text(_SUBAGENT_USAGE_ATTRS, 'model')}, ur.model)"),
    ("api_calls", f"coalesce({_json_count(_SUBAGENT_USAGE_ATTRS, 'api_calls', _INT_DIGITS)}, ur.groups)"),
    *((c, _json_count(_SUBAGENT_USAGE_ATTRS, c, _INT_DIGITS)) for c in _SUBAGENT_COUNTS),
    ("tools", _json_typed(_SUBAGENT_USAGE_ATTRS, "tools", "object")),
    ("skills", _json_typed(_SUBAGENT_USAGE_ATTRS, "skills", "object")),
    ("commands", _json_typed(_SUBAGENT_USAGE_ATTRS, "commands", "array")),
    ("compactions", _json_typed(_SUBAGENT_USAGE_ATTRS, "compactions", "array")),
    # hook: the agent has its own records (a usage event or requests); heuristic: start/stop only.
    ("attribution", "CASE WHEN ue.ts IS NOT NULL OR ur.first_ts IS NOT NULL THEN 'hook' ELSE 'heuristic' END"),
    (
        "attrs",
        f"CASE WHEN jsonb_typeof(ue.attrs) = 'object' "
        f"THEN nullif(ue.attrs - {_text_array(_SUBAGENT_NOT_ATTRS)}, '{{}}'::jsonb) END",
    ),
)


def _subagent_set(column: str) -> str:
    """The merge of one column into the stored row; a NULL never overwrites."""
    if column == "attribution":  # own records seen once stay the row's source, as their tokens do
        return (
            "attribution = CASE WHEN 'hook' IN (si.attribution, EXCLUDED.attribution) THEN 'hook' "
            "ELSE coalesce(EXCLUDED.attribution, si.attribution) END"
        )
    if column == "attrs":  # key by key, newer over older, never removing a key
        return "attrs = nullif(coalesce(si.attrs, '{}'::jsonb) || coalesce(EXCLUDED.attrs, '{}'::jsonb), '{}'::jsonb)"
    return f"{column} = coalesce(EXCLUDED.{column}, si.{column})"


def _subagent_hook(event: str, order: str) -> str:
    """The agent's first agent.subagent.* hook event of type `event` in `order`."""
    return (
        f"SELECT h.ts, h.agent_type, h.tool_use_id, h.attrs FROM hook_events h "
        f"WHERE h.session_id = k.session_id AND h.event_type = {_literal(event)} AND h.agent_id = a.agent_id "
        f"ORDER BY {order} LIMIT 1"
    )


_LATEST_FIRST = "h.ts DESC, h.ingest_seq DESC"
# The request groups: (request id or else message id, raw model); a row with neither id is
# a group of its own.
_REQUEST_GROUP = (
    "coalesce(nullif(u.request_id, ''), nullif(u.message_id, '')), coalesce(u.model_raw, ''), "
    "CASE WHEN coalesce(nullif(u.request_id, ''), nullif(u.message_id, '')) IS NULL "
    "THEN u.tableoid::text || u.ctid::text END"
)

_SUBAGENT_INVOCATIONS = f"""INSERT INTO subagent_invocations AS si ({", ".join(c for c, _ in _SUBAGENT_VALUES)},
                                                session_id, agent_id)
    SELECT {", ".join(v for _, v in _SUBAGENT_VALUES)}, k.session_id, a.agent_id
    FROM (SELECT DISTINCT session_id FROM {_KEYS} WHERE kinds & {_SESSION_KEY_BITS} <> 0 AND session_id <> '') k
    CROSS JOIN LATERAL (
        SELECT h.agent_id FROM hook_events h
        WHERE h.session_id = k.session_id AND h.event_type = ANY({_text_array(_SUBAGENT_HOOK_TYPES)})
          AND h.agent_id <> '' AND octet_length(h.agent_id) <= {_MAX_KEY_BYTES}
        UNION
        SELECT u.agent_id FROM usage_requests u
        WHERE u.session_id = k.session_id AND u.agent_id <> '' AND octet_length(u.agent_id) <= {_MAX_KEY_BYTES}
    ) a
    LEFT JOIN subagent_invocations cur ON cur.session_id = k.session_id AND cur.agent_id = a.agent_id
    LEFT JOIN LATERAL ({_subagent_hook(_SUBAGENT_USAGE, _LATEST_FIRST)}) ue ON true
    LEFT JOIN LATERAL ({_subagent_hook(_SUBAGENT_START, "h.ts, h.ingest_seq")}) ss ON true
    LEFT JOIN LATERAL ({_subagent_hook(_SUBAGENT_STOP, _LATEST_FIRST)}) sp ON true
    LEFT JOIN LATERAL (
        SELECT h.agent_type FROM hook_events h
        WHERE h.session_id = k.session_id AND h.event_type IN ({_literal(_SUBAGENT_START)}, {_literal(_SUBAGENT_STOP)})
          AND h.agent_id = a.agent_id AND h.agent_type <> ''
        ORDER BY {_LATEST_FIRST} LIMIT 1
    ) sa ON true
    -- The agent's requests: the earliest time, the request groups, the model with the most groups.
    CROSS JOIN LATERAL (
        SELECT min(m.first_ts) AS first_ts, sum(m.n)::int AS groups,
               (array_agg(m.model ORDER BY m.n DESC, m.model COLLATE "C") FILTER (WHERE m.model <> ''))[1] AS model,
               (SELECT u.agent_type FROM usage_requests u
                WHERE u.session_id = k.session_id AND u.agent_id = a.agent_id AND u.agent_type <> ''
                ORDER BY u.ts DESC, u.agent_type COLLATE "C" DESC LIMIT 1) AS agent_type
        FROM (
            SELECT g.model, count(*) AS n, min(g.first_ts) AS first_ts
            FROM (SELECT min(u.ts) AS first_ts, max(u.model) AS model FROM usage_requests u
                  WHERE u.session_id = k.session_id AND u.agent_id = a.agent_id
                  GROUP BY {_REQUEST_GROUP}) g
            GROUP BY g.model
        ) m
    ) ur
    -- started_at: the usage event, else the start event, else the earliest request, which only fills
    -- an empty value (it never replaces a stored start with a later request time over a purged tail).
    -- ended_at: the usage event, else the stop event; never a request time.
    CROSS JOIN LATERAL (
        SELECT coalesce({_json_ts(
            _SUBAGENT_USAGE_ATTRS, "started_at")}, ss.ts, least(cur.started_at, ur.first_ts)) AS started_at,
               coalesce({_json_ts(_SUBAGENT_USAGE_ATTRS, "ended_at")}, sp.ts) AS ended_at
    ) tm
    ON CONFLICT (session_id, agent_id) DO UPDATE SET
        {", ".join(_subagent_set(c) for c, _ in _SUBAGENT_VALUES)}"""


def _hook_key(column: str, limit: int = _MAX_KEY_BYTES) -> str:
    """A hook text that becomes part of a rollup key: non-empty and bounded like ingest's span keys
    (never truncated, never an index row too large)."""
    return f"{column} <> '' AND octet_length({column}) <= {limit}"


# Counter fallback. A (day, session) pair whose UTC day has no span of kind TOOL,
# TOOL_EXECUTION or INTERACTION takes its SPAN_FACTS rows from hook_events. The test is on the
# kind, never on the span name. Tool calls, turns, files and agents have one source per pair:
# their hook branches run only where the span branch finds nothing. Skills are read from both on
# every pair, and each skill invocation is counted once: a hook event of a call that has a span, or
# a fork whose initiator is counted, is left out.
_NO_SPAN_OF_KIND = (
    f"NOT EXISTS (SELECT 1 FROM spans s WHERE s.session_id = k.session_id AND s.span_kind IN {_ANY_SPAN_KIND} "
    f"AND s.ts >= {_DAY_LO} AND s.ts < {_DAY_HI})"
)
_TOOL_START = "agent.tool.start"
_TOOL_DENIED = "agent.tool.denied"
# A turn is an interaction the user started that talks to the model. An interaction span is not a turn when, in order:
# 1. its user_prompt is an auto prompt: the agent.prompt.submit hook of the same prompt_id is a Claude Code hook
#    whose body starts with one of CLAUDE_CODE_AUTO_PROMPT_PREFIXES (the user did not start it);
# 2. it is a slash command with no api_request or api_error on the same span (it never talked to the model);
# 3. it is a Claude Code span whose user_prompt has a prompt_id but no command, with no api_request or api_error,
#    no agent.prompt.submit hook of that prompt_id, while the session has a prompt hook carrying a prompt_id within an
#    hour of the span (the plugin is present): a message Claude Code injected without firing the prompt hook (a
#    <task-notification> it never answered);
# otherwise it is a turn. An interrupted typed prompt sends no request and is still a turn by its hook. Limits:
# without plugin hooks an injected message stays a turn, as an auto prompt does; in a plugin session an interrupted
# typed prompt whose hook is lost is not a turn until the hook arrives. The rows are paired with the span within
# _CROSS_MIDNIGHT of its ts, the reach at which ingest marks a row's neighbouring day, and each lookup is
# bounded by session_id and ts to use the (session_id, ts) indexes. NOT EXISTS, never a JOIN, so a
# duplicated user_prompt row cannot count a span twice.
_TURN_WINDOW = f"interval '{int(_CROSS_MIDNIGHT.total_seconds())} seconds'"
# Turn classification keeps its original trim set (not the shared blank set).
_AUTO_PROMPT_TRIM = "E' \\t\\r\\n'"
_IS_AUTO_PROMPT = (
    f"({is_claude_code('h')} AND ("
    + " OR ".join(
        f"starts_with(ltrim(h.prompt_body, {_AUTO_PROMPT_TRIM}), {_literal(p)})"
        for p in CLAUDE_CODE_AUTO_PROMPT_PREFIXES
    )
    + "))"
)


def _near_span(alias: str) -> str:
    """Rows of the interaction span's session within the turn window of its ts."""
    return (
        f"{alias}.session_id = s.session_id "
        f"AND {alias}.ts >= s.ts - {_TURN_WINDOW} AND {alias}.ts <= s.ts + {_TURN_WINDOW}"
    )


_SPAN_PROMPT = f"AND l.span_id = s.span_id AND l.event_kind = {int(EventKind.USER_PROMPT)}"
_NO_SPAN_REQUEST = (
    f"NOT EXISTS (SELECT 1 FROM log_events r WHERE {_near_span('r')} AND r.span_id = s.span_id "
    f"AND {real_model_request('r')})"
)
_IS_PROMPT_HOOK = f"h.event_type = {_literal(_PROMPT_SUBMIT)}"
_REAL_TURN = (
    f"NOT EXISTS (SELECT 1 FROM log_events l WHERE {_near_span('l')} {_SPAN_PROMPT} AND l.prompt_id IS NOT NULL "
    f"AND EXISTS (SELECT 1 FROM hook_events h WHERE {_near_span('h')} "
    f"AND {_IS_PROMPT_HOOK} AND h.prompt_id = l.prompt_id AND {_IS_AUTO_PROMPT})) "
    f"AND NOT EXISTS (SELECT 1 FROM log_events l WHERE {_near_span('l')} {_SPAN_PROMPT} "
    "AND btrim(l.command_name) <> '' "
    f"AND {_NO_SPAN_REQUEST}) "
    "AND NOT EXISTS (SELECT 1 FROM log_events l WHERE starts_with(s.span_name, 'claude_code.') "
    f"AND {_near_span('l')} {_SPAN_PROMPT} AND l.prompt_id IS NOT NULL "
    "AND coalesce(btrim(l.command_name), '') = '' "
    f"AND {_NO_SPAN_REQUEST} "
    f"AND NOT EXISTS (SELECT 1 FROM hook_events h WHERE {_near_span('h')} "
    f"AND {_IS_PROMPT_HOOK} AND h.prompt_id = l.prompt_id) "
    f"AND EXISTS (SELECT 1 FROM hook_events h WHERE {_near_span('h')} "
    f"AND {_IS_PROMPT_HOOK} AND h.prompt_id IS NOT NULL))"
)
_IS_TOOL_START = f"h.event_type = {_literal(_TOOL_START)}"
_IS_SUBAGENT_START = f"h.event_type = {_literal(_SUBAGENT_START)}"
# A count of subagent starts takes each agent_id once: an agent continued by SendMessage starts again.
_IS_FIRST_SUBAGENT_START = f"({_IS_SUBAGENT_START} AND {first_subagent_start('h')})"
_IS_DISPATCH = f"h.event_type = {_literal(SKILL_DISPATCH_EVENT)}"
# A skill invocation is counted by its initiator: a Skill TOOL span or agent.tool.start (the model), or
# agent.skill.dispatch (a slash command). agent.tool.start fires alongside the TOOL span of the very
# same call (same tool_use_id), so it is dropped when that span exists, within the window other
# evidence in this file joins on (ts - 1 hour .. ts + 1 day); a same-named span of another call
# never drops it. A forked skill also sends the agent.subagent.start of its fork; the fork is
# dropped when it joins a counted initiator by an exact key, and counts on its own otherwise.
# A start without a tool_use_id cannot be tied to its span: it counts only where the day has no span.
_NO_SKILL_SPAN_OF_CALL = (
    f"(CASE WHEN h.tool_use_id <> '' THEN NOT EXISTS (SELECT 1 FROM spans sk WHERE sk.session_id = h.session_id "
    f"AND sk.span_kind = {_TOOL} AND sk.tool_use_id = h.tool_use_id AND sk.skill_name <> '' "
    f"AND sk.ts >= h.ts - interval '1 hour' AND sk.ts < h.ts + interval '1 day') ELSE {_NO_SPAN_OF_KIND} END)"
)


# h is the fork of a slash command (the reader's timeline pairs by the same rule); a fork a Skill call names
# never is, and one without a skill name is a skill, not an agent, once paired.
_FORK_OF_DISPATCH = fork_of_dispatch("h")
# A fork of a counted Skill call is a skill, never an agent, with or without a skill name; one named by an
# uncounted call stays an agent, so the invocation still counts once.
_IS_SKILL_FORK = fork_of_counted_call("h")
# A skill-tagged agent.subagent.start is a skill only from Claude Code, the client whose initiator it joins.
_SKILL_TAG_READ = f"(coalesce(h.skill_name, '') <> '' AND {is_claude_code('h')})"
_SKILL_HOOK_NOT_DUPED = (
    f"((NOT ({_IS_TOOL_START}) OR {_NO_SKILL_SPAN_OF_CALL}) "
    f"AND (NOT ({_IS_SUBAGENT_START}) OR ({is_claude_code('h')} "
    f"AND NOT ({_IS_SKILL_FORK} OR {_FORK_OF_DISPATCH}))))"
)
# A denied Skill call's agent.tool.start is no invocation.
_SKILL_START_RAN = executed_tool_start("h", "Skill")
# The hook events a skill invocation is counted by: tool_facts_daily's skill_count and kind 2 of invocations_hourly.
_COUNTED_SKILL_HOOK = (
    f"(({_IS_TOOL_START} AND {_SKILL_START_RAN}) OR {_IS_DISPATCH} OR {_IS_FIRST_SUBAGENT_START}) "
    f"AND {_hook_key('h.skill_name')} AND {_SKILL_HOOK_NOT_DUPED}"
)
# file_path of agent.tool.start has no typed hook column: it is kept in attrs.
_HOOK_FILE_PATH = _json_text("h.attrs", "file_path")
# A single-file call is classified by its tool name; a Copilot apply_patch by the header of its patch
# (*** Add File: / *** Update File:, a Delete File counts as neither) and a str_replace_editor `create` command
# as a write only, since the CLI sends no per-file type for one file.
_PATCH_IS = f"h.tool_name = {_literal(PATCH_TOOL)}"
_CREATE_COMMAND_RE = r'[,{]\s*"command"\s*:\s*"create"\s*[,}]'
_CREATE_IS = (
    f"(h.tool_name = {_literal(CREATE_COMMAND_TOOL)} "
    f"AND coalesce(h.tool_input, '') ~ {_literal(_CREATE_COMMAND_RE)})"
)
_PATCH_ADD_RE = r'(^|\\n|\n)[*]{3} Add File:'
_PATCH_UPDATE_RE = r'(^|\\n|\n)[*]{3} Update File:'
_HOOK_IS_WRITE = (
    f"(h.tool_name = ANY({_text_array(WRITE_TOOLS)}) OR {_CREATE_IS} "
    f"OR ({_PATCH_IS} AND coalesce(h.tool_input, '') ~ {_literal(_PATCH_ADD_RE)}))"
)
_HOOK_IS_EDIT = (
    f"((h.tool_name = ANY({_text_array(EDIT_TOOLS)}) AND NOT {_CREATE_IS}) "
    f"OR ({_PATCH_IS} AND coalesce(h.tool_input, '') ~ {_literal(_PATCH_UPDATE_RE)}))"
)


def _carries_lines(alias: str) -> str:
    """An agent.tool.end row whose lines_added is a JSON number."""
    return f"{alias}.event_type = {_literal(_TOOL_END)} AND jsonb_typeof({alias}.attrs->'lines_added') = 'number'"


# Public alias: the ingestor builds its lines-source predicates from the same text.
carries_lines_sql = _carries_lines

# A session takes its lines from one source: its agent.tool.end hook events when any of them carries a numeric
# lines_added (exact per call), else the OTel lines metric (which counts a new file one line too many).
_LINES_SESSION = f"EXISTS (SELECT 1 FROM hook_events x WHERE x.session_id = k.session_id AND {_carries_lines('x')})"
# Among the agent.tool.end rows carrying lines, a re-sent one of a tool_use_id counts once (the earliest); one
# without a tool_use_id counts as stored.
_FIRST_TOOL_END = (
    f"(coalesce(h.tool_use_id, '') = '' OR NOT EXISTS (SELECT 1 FROM hook_events p "
    f"WHERE p.session_id = h.session_id AND {_carries_lines('p')} AND p.tool_use_id = h.tool_use_id "
    f"AND (p.ts, p.ingest_seq) < (h.ts, h.ingest_seq)))"
)


def _hook_lines(key: str) -> str:
    """A line count of an agent.tool.end: a non-negative JSON number in attrs; anything else counts 0."""
    count = _json_count("h.attrs", key, len(str(_MAX_COUNTER)) - 1)
    return f"coalesce(CASE WHEN jsonb_typeof(h.attrs->{_literal(key)}) = 'number' THEN {count} END, 0)"


_HOOK_LINES_ADDED = _hook_lines("lines_added")
_HOOK_LINES_REMOVED = _hook_lines("lines_removed")


RECOMPUTE: list[str] = [
    # First: cost_daily and the session_usage tables read the requests it builds.
    _BUILD_REQUESTS,
    *_COST_DAILY,
    *_SESSION_USAGE,
    *_SESSION_USAGE_HOURLY,
    # A lines_daily row means the lines are known, zero included; only active_time_daily omits all-zero rows.
    *_replace_daily(
        "lines_daily",
        _METRICS | _SPANS,
        f"""(day, session_id, user_email, model_name, lines_added, lines_removed)
        SELECT k.day, k.session_id, coalesce(m.user_email, ''), coalesce(m.model, ''),
               sum({_LINES_ADDED}), sum({_LINES_REMOVED})
        {_in_day("m", "metric_points")}
        WHERE k.kinds & {_METRICS | _SPANS} <> 0 AND m.metric_name = ANY({_text_array(LINES_METRICS)})
          AND NOT {_LINES_SESSION}
        GROUP BY 1, 2, 3, 4
        UNION ALL
        SELECT k.day, k.session_id, coalesce(h.user_email, ''), '', sum({_HOOK_LINES_ADDED}), sum({_HOOK_LINES_REMOVED})
        {_in_day("h", "hook_events")}
        WHERE k.kinds & {_METRICS | _SPANS} <> 0 AND {_carries_lines("h")} AND {_FIRST_TOOL_END}
          AND {_LINES_SESSION}
        GROUP BY 1, 2, 3""",
    ),
    *_replace_daily(
        "active_time_daily",
        _METRICS,
        f"""(day, session_id, user_email, active_ms_user, active_ms_cli)
        SELECT k.day, k.session_id, coalesce(m.user_email, ''), sum({_ACTIVE_MS_USER}), sum({_ACTIVE_MS_CLI})
        {_in_day("m", "metric_points")}
        WHERE k.kinds & {_METRICS} <> 0 AND m.metric_name = ANY({_text_array(ACTIVE_TIME_METRICS)})
        GROUP BY 1, 2, 3
        HAVING sum({_ACTIVE_MS_USER}) <> 0 OR sum({_ACTIVE_MS_CLI}) <> 0""",
    ),
    *_replace_daily(
        "turns_daily",
        _SPANS,
        f"""(day, session_id, turns)
        SELECT k.day, k.session_id, count(*)
        {_in_day("s", "spans")}
        WHERE k.kinds & {_SPANS} <> 0 AND k.session_id <> '' AND s.span_kind = {_INTERACTION} AND {_REAL_TURN}
        GROUP BY 1, 2
        UNION ALL
        SELECT k.day, k.session_id, count(*)
        {_in_day("h", "hook_events")}
        WHERE k.kinds & {_SPANS} <> 0 AND k.session_id <> '' AND h.event_type = {_literal(_PROMPT_SUBMIT)}
          AND {_NO_SPAN_OF_KIND}
          AND {_IS_AUTO_PROMPT} IS NOT TRUE
        GROUP BY 1, 2""",
    ),
    *_replace_daily(
        "tool_facts_daily",
        _SPANS,
        # The span branch and the skill-only hook-fallback branch are not mutually exclusive on
        # _NO_SPAN_OF_KIND: a session can have both a real TOOL span (branch 1)
        # and a slash-command skill with no matching span (branch 3) on the same day. _replace_daily
        # is a plain DELETE+INSERT with no merge across UNION ALL arms, so without this outer sum
        # two rows for the same (day, session_id) would violate the primary key. Wrapping the three
        # branches and summing collapses them to one row per key.
        f"""(day, session_id, tool_calls, agent_count, skill_count)
        SELECT day, session_id, sum(tool_calls)::bigint, sum(agent_count)::bigint, sum(skill_count)::bigint
        FROM (
        SELECT k.day, k.session_id,
               count(*) FILTER (WHERE s.tool_name <> '') AS tool_calls,
               count(*) FILTER (WHERE s.subagent_type <> '' AND {executed_agent_call_span("s")}) AS agent_count,
               count(*) FILTER (WHERE s.skill_name <> '' AND {executed_tool_span("s", "Skill")}) AS skill_count
        {_in_day("s", "spans")}
        WHERE k.kinds & {_SPANS} <> 0 AND k.session_id <> '' AND s.span_kind = {_TOOL}
        GROUP BY 1, 2
        UNION ALL
        SELECT k.day, k.session_id,
               count(*) FILTER (WHERE {_IS_TOOL_START} AND h.tool_name <> ''),
               count(*) FILTER (WHERE {_IS_FIRST_SUBAGENT_START} AND NOT {_SKILL_TAG_READ}
                                 AND NOT {_IS_SKILL_FORK} AND NOT {_FORK_OF_DISPATCH}
                                 AND {_hook_key("h.agent_type")}),
               0
        {_in_day("h", "hook_events")}
        WHERE k.kinds & {_SPANS} <> 0 AND k.session_id <> ''
          -- agent.tool.error/agent.tool.denied never get an agent.tool.end hook or span (a denied/errored
          -- call still counts as session activity), so they admit a row here too; the tool_calls FILTER
          -- above stays scoped to _IS_TOOL_START so a denied/errored-only call never inflates the count.
          AND h.event_type IN (
              {_literal(_TOOL_START)}, {_literal(_SUBAGENT_START)}, {_literal(_TOOL_ERROR)}, {_literal(_TOOL_DENIED)}
          )
          AND {_NO_SPAN_OF_KIND}
        GROUP BY 1, 2
        UNION ALL
        SELECT k.day, k.session_id, 0, 0, count(*)
        {_in_day("h", "hook_events")}
        WHERE k.kinds & {_SPANS} <> 0 AND k.session_id <> '' AND {_COUNTED_SKILL_HOOK}
        GROUP BY 1, 2
        ) x
        GROUP BY 1, 2""",
    ),
    *_replace_daily(
        "session_files_daily",
        _SPANS,
        # is_written/is_edited require a CONFIRMED successful call, never just the call itself:
        # a denied or failed Write/Edit must not count as a file touched. The span branch checks
        # the matching execution span's success; the hook fallback checks for agent.tool.end
        # (which, unlike agent.tool.denied/agent.tool.error, only fires on a completed call).
        f"""(day, session_id, file_path, is_written, is_edited)
        SELECT k.day, k.session_id, s.file_path,
               coalesce(bool_or(s.tool_name = ANY({_text_array(WRITE_TOOLS)}) AND e.success = 'true'), false),
               coalesce(bool_or(s.tool_name = ANY({_text_array(EDIT_TOOLS)}) AND e.success = 'true'), false)
        {_in_day("s", "spans")}
        LEFT JOIN LATERAL (
            SELECT max(x.success) AS success FROM spans x
            WHERE x.span_kind = {_EXEC} AND x.tool_use_id = s.tool_use_id
              AND x.ts >= s.ts - interval '1 hour' AND x.ts < s.ts + interval '1 day'
        ) e ON s.tool_use_id <> ''
        WHERE k.kinds & {_SPANS} <> 0 AND k.session_id <> '' AND s.span_kind = {_TOOL} AND s.file_path <> ''
        GROUP BY 1, 2, 3
        UNION ALL
        SELECT k.day, k.session_id, f.file_path,
               coalesce(bool_or(f.is_write AND e.ended), false),
               coalesce(bool_or(f.is_edit AND e.ended), false)
        {_in_day("h", "hook_events")}
        LEFT JOIN LATERAL (
            SELECT true AS ended, {_json_typed("x.attrs", "files", "array")} AS files FROM hook_events x
            WHERE x.session_id = k.session_id AND x.event_type = {_literal(_TOOL_END)} AND x.tool_use_id = h.tool_use_id
              AND x.ts >= h.ts - interval '1 hour' AND x.ts < h.ts + interval '1 day'
            LIMIT 1
        ) e ON h.tool_use_id <> ''
        -- A multi-file call (Copilot apply_patch) lists its files on the agent.tool.end, each with its own type
        -- (write / edit / delete): one row per file, classified by that type. Every other call is the single
        -- attrs.file_path of its start, classified by the tool name.
        CROSS JOIN LATERAL (
            SELECT {_json_text("fe.v", "file_path")} AS file_path,
                   fe.v->>'type' = 'write' AS is_write, fe.v->>'type' = 'edit' AS is_edit
            FROM jsonb_array_elements(e.files) AS fe(v)
            UNION ALL
            SELECT {_HOOK_FILE_PATH}, {_HOOK_IS_WRITE}, {_HOOK_IS_EDIT}
            WHERE e.files IS NULL OR jsonb_array_length(e.files) = 0
        ) f
        WHERE k.kinds & {_SPANS} <> 0 AND k.session_id <> '' AND {_IS_TOOL_START}
          AND {_hook_key("f.file_path", MAX_PATH_BYTES)} AND {_NO_SPAN_OF_KIND}
        GROUP BY 1, 2, 3""",
    ),
    # Hourly invocations: kinds 1-3 come from spans (hooks on a fallback pair), kind 4 (slash commands)
    # from user prompts.
    f"DELETE FROM invocations_hourly t USING {_KEYS} k WHERE k.kinds & {_SPANS} <> 0 AND t.kind IN (1, 2, 3) "
    f"AND t.session_id = k.session_id AND t.hour >= {_DAY_LO} AND t.hour < {_DAY_HI}",
    f"DELETE FROM invocations_hourly t USING {_KEYS} k WHERE k.kinds & {_LOG} <> 0 AND t.kind = 4 "
    f"AND t.session_id = k.session_id AND t.hour >= {_DAY_LO} AND t.hour < {_DAY_HI}",
    # A tool call succeeded when its execution span (any session: the join is on
    # tool_use_id alone) says so; the execution starts after the tool span, within a day.
    # The kind-2 span and hook-fallback arms are not mutually exclusive on one blanket gate: the hook
    # arm's _SKILL_HOOK_NOT_DUPED drops only the agent.tool.start of a call its TOOL span already
    # counts, and a fork joined to a counted initiator (a counted Skill call or a slash-command
    # dispatch), not every session+day a same-named span exists in. A real Skill-tool span and an unrelated
    # agent.skill.dispatch/skill-tagged agent.subagent.start of the same skill name can land in the
    # same hour. Wrapping all seven arms and summing (as tool_facts_daily does) collapses them to one
    # row per (hour, session_id, kind, name) instead of a UniqueViolationError on the primary key.
    f"""INSERT INTO invocations_hourly (hour, session_id, kind, name, calls, success)
    SELECT hour, session_id, kind, name, sum(calls)::bigint, sum(success)::bigint
    FROM (
    SELECT date_trunc('hour', t.ts, 'UTC') AS hour, k.session_id, 1 AS kind, t.tool_name AS name, count(*) AS calls,
           count(*) FILTER (WHERE e.success = 'true') AS success
    {_in_day("t", "spans")}
    LEFT JOIN LATERAL (
        SELECT max(x.success) AS success FROM spans x
        WHERE x.span_kind = {_EXEC} AND x.tool_use_id = t.tool_use_id
          AND x.ts >= t.ts - interval '1 hour' AND x.ts < t.ts + interval '1 day'
    ) e ON t.tool_use_id <> ''
    WHERE k.kinds & {_SPANS} <> 0 AND t.span_kind = {_TOOL} AND t.tool_name <> ''
    GROUP BY 1, 2, 4
    UNION ALL
    -- Fallback: a tool call succeeded when an agent.tool.end of the session carries its tool_use_id
    -- (one per start, counted in the start's hour, within the reach the span join above uses).
    SELECT date_trunc('hour', h.ts, 'UTC'), k.session_id, 1, h.tool_name, count(*), count(e.ended)
    {_in_day("h", "hook_events")}
    LEFT JOIN LATERAL (
        SELECT true AS ended FROM hook_events x
        WHERE x.session_id = k.session_id AND x.event_type = {_literal(_TOOL_END)} AND x.tool_use_id = h.tool_use_id
          AND x.ts >= h.ts - interval '1 hour' AND x.ts < h.ts + interval '1 day'
        LIMIT 1
    ) e ON h.tool_use_id <> ''
    WHERE k.kinds & {_SPANS} <> 0 AND {_IS_TOOL_START} AND {_hook_key("h.tool_name")} AND {_NO_SPAN_OF_KIND}
    GROUP BY 1, 2, 4
    UNION ALL
    SELECT date_trunc('hour', t.ts, 'UTC'), k.session_id, 2, t.skill_name, count(*), 0
    {_in_day("t", "spans")}
    WHERE k.kinds & {_SPANS} <> 0 AND t.span_kind = {_TOOL} AND t.skill_name <> ''
      AND {executed_tool_span("t", "Skill")}
    GROUP BY 1, 2, 4
    UNION ALL
    -- The hook initiators, and a skill-tagged fork with no counted initiator, as tool_facts_daily's skill_count.
    SELECT date_trunc('hour', h.ts, 'UTC'), k.session_id, 2, h.skill_name, count(*), 0
    {_in_day("h", "hook_events")}
    WHERE k.kinds & {_SPANS} <> 0 AND {_COUNTED_SKILL_HOOK}
    GROUP BY 1, 2, 4
    UNION ALL
    SELECT date_trunc('hour', t.ts, 'UTC'), k.session_id, 3, t.subagent_type, count(*), 0
    {_in_day("t", "spans")}
    WHERE k.kinds & {_SPANS} <> 0 AND t.span_kind = {_TOOL} AND t.subagent_type <> ''
      AND {executed_agent_call_span("t")}
    GROUP BY 1, 2, 4
    UNION ALL
    -- A fork of a skill (skill-tagged, started by a Skill call or paired with a slash command) is a skill,
    -- never also an agent here.
    SELECT date_trunc('hour', h.ts, 'UTC'), k.session_id, 3, h.agent_type, count(*), 0
    {_in_day("h", "hook_events")}
    WHERE k.kinds & {_SPANS} <> 0 AND {_IS_FIRST_SUBAGENT_START} AND NOT {_SKILL_TAG_READ}
      AND NOT {_IS_SKILL_FORK} AND NOT {_FORK_OF_DISPATCH} AND {_hook_key("h.agent_type")} AND {_NO_SPAN_OF_KIND}
    GROUP BY 1, 2, 4
    UNION ALL
    SELECT date_trunc('hour', l.ts, 'UTC'), k.session_id, 4, l.command_name, count(*), 0
    {_in_day("l", "log_events")}
    WHERE
      k.kinds & {_LOG} <> 0
      AND l.event_kind = {int(EventKind.USER_PROMPT)}
      AND l.command_name <> ''
      AND l.command_name <> ALL({_text_array(BUILTIN_COMMAND_NAMES)})
    GROUP BY 1, 2, 4
    ) x
    GROUP BY 1, 2, 3, 4""",
    # Per session, from all of the session's rows (not only the claimed day). Skills accumulate,
    # so a skill whose raw rows passed retention is kept.
    f"""INSERT INTO session_skills (session_id, skill_name, updated_at)
    SELECT DISTINCT l.session_id, l.skill_name, now()
    FROM (SELECT DISTINCT session_id FROM {_KEYS} WHERE kinds & {_LOG} <> 0 AND session_id <> '') k
    JOIN log_events l ON l.session_id = k.session_id
    WHERE l.event_kind = {int(EventKind.SKILL_ACTIVATED)} AND l.skill_name <> ''
    ON CONFLICT (session_id, skill_name) DO UPDATE SET updated_at = EXCLUDED.updated_at""",
    # Dimensions come from the 13 dimension hook types, identity (JWT email, developer
    # name) from every hook event. The start is the first dimension hook other than a session end (a lone end of a
    # session that never ran does not start it, see `_MERGED_START`); the end (last_event_at) is the last
    # real-work hook only, so a lifecycle hook a reopen stamps (session start/end, notification) does not move it.
    # A recompute sees only the raw rows still kept, so it merges into the stored row: when it
    # starts later than the stored start, the earliest rows are gone and the stored earliest
    # values stay.
    f"""INSERT INTO session_dims AS sd (session_id, started_at, last_event_at, repository, branch, repo_remote,
                                       project_name, developer_name, first_prompt, jwt_email, dev_name_max, updated_at)
    SELECT h.session_id,
           min(h.ts) FILTER (WHERE h.event_type = ANY({_START_TYPES})),
           max(h.ts) FILTER (WHERE h.event_type = ANY({_ACTIVITY_TYPES})),
           {_earliest("cwd")}, {_earliest("git_branch")}, {_earliest("repo_remote")},
           {_earliest("codemie_project_name")}, {_earliest("developer_name")},
           {_earliest("prompt_body", _PROMPT_OK, value=_CLEANED)},
           max(h.user_email COLLATE "C") FILTER (WHERE h.user_email <> ''),
           max(h.developer_name COLLATE "C") FILTER (WHERE h.developer_name <> ''),
           now()
    FROM (SELECT DISTINCT session_id FROM {_KEYS} WHERE kinds & {_DIMS} <> 0 AND session_id <> '') k
    JOIN hook_events h ON h.session_id = k.session_id
    CROSS JOIN LATERAL (SELECT {_CLEAN_PROMPT} AS cp) c
    GROUP BY h.session_id
    -- A bound session (owner_email set, EPMCDME-16440) keeps its stored project and owner: the binding is
    -- stored state the ingest wrote, which no replayed or older raw row changes; its columns are not written here.
    ON CONFLICT (session_id) DO UPDATE SET
        started_at = {_MERGED_START},
        last_event_at = GREATEST(sd.last_event_at, EXCLUDED.last_event_at),
        {", ".join(f"{c} = {_bound_kept(c, _earliest_merged(c))}" for c in _EARLIEST_COLUMNS)},
        jwt_email = {_bound_kept("jwt_email", 'GREATEST(sd.jwt_email COLLATE "C", EXCLUDED.jwt_email COLLATE "C")')},
        dev_name_max = GREATEST(sd.dev_name_max COLLATE "C", EXCLUDED.dev_name_max COLLATE "C"),
        updated_at = EXCLUDED.updated_at""",
    # SESSION last: the session columns read the rollups above.
    _SESSION_DIMS,
    _SUBAGENT_INVOCATIONS,
]

# Keys deferred after a timeout carry a marked_at in the future: they are not due before it.
# Keys flagged `alone` (see _TIMEOUT_STRIKES) are never claimed in a batch.
_READ_KEYS = """
SELECT day, session_id, kinds, version, timeouts FROM rollup_dirty
WHERE NOT alone AND marked_at <= clock_timestamp() ORDER BY marked_at LIMIT $1"""
_READ_ALONE_KEY = """
SELECT day, session_id, kinds, version, timeouts FROM rollup_dirty
WHERE alone AND marked_at <= clock_timestamp() ORDER BY marked_at LIMIT 1"""
# Rows locked in the order ingest locks them, as everywhere.
_FLAG_ALONE = """
WITH k AS (
    SELECT d.day, d.session_id FROM rollup_dirty d
    JOIN unnest($1::date[], $2::text[]) AS u(day, session_id) USING (day, session_id)
    ORDER BY d.day, d.session_id FOR UPDATE OF d
)
UPDATE rollup_dirty r SET alone = true FROM k WHERE r.day = k.day AND r.session_id = k.session_id"""
_CREATE_KEYS = (
    f"CREATE TEMP TABLE IF NOT EXISTS {_KEYS} (day date, session_id text, kinds int, version bigint) "
    "ON COMMIT DELETE ROWS"
)
_LOAD_KEYS = f"INSERT INTO {_KEYS} SELECT * FROM unnest($1::date[], $2::text[], $3::int[], $4::int8[])"
# The start day of each session, read without a row lock (see `_recompute`); NULL for a row with no start yet, so a
# session that has a row is told apart from one whose row is gone.
_START_DAYS = """
SELECT session_id, (started_at AT TIME ZONE 'UTC')::date AS day
FROM session_dims WHERE session_id = ANY($1::text[])"""


async def _start_days(
    conn: asyncpg.Connection, session_ids: list[str], statement_timeout: float | None = None
) -> dict[str, date | None]:
    """The start day of each of the sessions that has a row in `session_dims` now (None: the row has no start). The
    caller bounds the read with `asyncio.timeout` and passes the same limit as `statement_timeout`: without it asyncpg
    would apply the pool's command timeout."""
    if not session_ids:
        return {}
    rows = await conn.fetch(_START_DAYS, session_ids, timeout=statement_timeout)
    return {r["session_id"]: r["day"] for r in rows}


def _key_days(keys: list[asyncpg.Record]) -> dict[str, set[date]]:
    """Every day a session has a claimed key on (a session may have keys on several days)."""
    days: dict[str, set[date]] = {}
    for k in keys:
        if k["session_id"]:
            days.setdefault(k["session_id"], set()).add(k["day"])
    return days


def _days_left(
    previous_days: Mapping[str, date | None], current: Mapping[str, date | None], key_days: Mapping[str, set[date]]
) -> set[date]:
    """The days the sessions of `previous_days` left: the day a session had before the rewrite when it is not the day
    it has now; every key day of a session that had none and whose row is gone (not in `current`). A session whose row
    is there with no start had no start day before or after, and leaves none."""
    left: set[date] = set()
    for session_id, before in previous_days.items():
        now = current.get(session_id)
        if before is not None:
            if before != now:
                left.add(before)
        elif session_id not in current:
            left |= key_days.get(session_id, set())
    return left


_MAX_UNTOUCHED = 10_000  # sessions kept for the next mark after a failed one

# Every claimed row is locked first, in (day, session_id) order: the order in which ingest
# upserts them, so the two cannot deadlock. A row an open ingest has marked again is locked
# once that ingest commits, and the next two statements see its new version.
_LOCK_CLAIMED_KEYS = f"""
SELECT 1 FROM rollup_dirty d JOIN {_KEYS} k USING (day, session_id)
ORDER BY d.day, d.session_id FOR UPDATE OF d"""
_RELEASE_KEYS = f"""
DELETE FROM rollup_dirty r USING {_KEYS} k
WHERE r.day = k.day AND r.session_id = k.session_id AND r.version = k.version"""
# A key marked again during the recompute is stale only since the recompute began.
_RESTAMP_KEYS = f"""
UPDATE rollup_dirty r SET marked_at = now(), timeouts = 0, alone = false FROM {_KEYS} k
WHERE r.day = k.day AND r.session_id = k.session_id AND r.version <> k.version AND r.marked_at < now()"""
# Whatever its version: a key that cannot be recomputed is usually marked again meanwhile.
_DROP_KEY = "DELETE FROM rollup_dirty WHERE day = $1 AND session_id = $2"
_DEFER_KEY = """
UPDATE rollup_dirty
SET timeouts = timeouts + 1, alone = true,
    marked_at = clock_timestamp() + make_interval(secs => (timeouts + 1) * $3::float8)
WHERE day = $1 AND session_id = $2"""
# Sorted locks, as everywhere ingest may mark the same keys (a late record of an old day).
_DROP_EXPIRED_KEYS = """
DELETE FROM rollup_dirty r USING (
    SELECT day, session_id FROM rollup_dirty WHERE day < $1 ORDER BY day, session_id FOR UPDATE
) expired
WHERE r.day = expired.day AND r.session_id = expired.session_id"""
# Backfill / repair: queue every (day, session) found in raw data, with the bits its records mark at
# ingest, intersected with the requested mask ($3). Bit 32 only for a non-empty session_id.
_RANGE = "ts >= ($1::date::timestamp AT TIME ZONE 'UTC') AND ts < (($2::date + 1)::timestamp AT TIME ZONE 'UTC')"
_RANGE_SHIFTED = (
    "ts >= (($1::date::timestamp + interval '1 hour') AT TIME ZONE 'UTC') "
    "AND ts < ((($2::date + 1)::timestamp + interval '1 hour') AT TIME ZONE 'UTC')"
)
_DAY_OF_TS = "(ts AT TIME ZONE 'UTC')::date"
_SESSION_IF_ANY = f"CASE WHEN session_id <> '' THEN {_SESSION} ELSE 0 END"
_FALLBACK_HOOKS = ", ".join(
    _literal(t)
    for t in (
        "agent.prompt.submit",
        "agent.tool.start",
        "agent.tool.end",
        "agent.tool.error",
        "agent.tool.denied",
        "agent.skill.dispatch",
        "agent.subagent.start",
    )
)
_ALL_BITS = _LOG | _DIMS | _SPANS | _METRICS | _USAGE | _SESSION


def _neighbour_day(reach: str) -> str:
    """The day on the other side of the nearer midnight when a row's `ts` lies within `reach` of it (bounds
    inclusive), else NULL: the rule of dirty._mark_near_midnight."""
    start = f"({_DAY_OF_TS}::timestamp AT TIME ZONE 'UTC')"
    return (
        f"CASE WHEN ts - {start} <= {reach} THEN {_DAY_OF_TS} - 1 "
        f"WHEN {start} + interval '1 day' - ts <= {reach} THEN {_DAY_OF_TS} + 1 END"
    )


# A skill initiator within 1 h of midnight also marks the next day, where its fork may start, as at ingest.
_SKILL_INITIATOR_HOOK = (
    f"(event_type = {_literal(SKILL_DISPATCH_EVENT)} "
    f"OR (event_type IN ({_literal(_TOOL_START)}, {_literal(_TOOL_END)}) AND tool_name = 'Skill'))"
)
# A finished agent call (AGENT_CALL_TOOLS) or Skill call of any client, and a TOOL_EXECUTION span, mark the day
# before at any time of day, as at ingest: the denied-call gate's evidence lies up to 1 day after the call, a
# fork's Skill initiator up to 1 day after the fork.
_FINISHED_DISPATCH_HOOK = (
    f"(event_type IN ({_literal(_TOOL_END)}, {_literal(_TOOL_ERROR)}) "
    f"AND tool_name IN ({', '.join(_literal(name) for name in (*AGENT_CALL_TOOLS, 'Skill'))}))"
)
# A TOOL_EXECUTION span and a finished Agent or Skill call within 1 h before midnight mark the next day too, as at
# ingest: the denied-call gate's evidence lies up to 1 h before the call.
_BEFORE_MIDNIGHT = f"(({_DAY_OF_TS} + 1)::timestamp AT TIME ZONE 'UTC') - ts <= interval '1 hour'"
# An event on the range's days or the day after marks the day before it: the range's days are all marked.
_RANGE_AND_NEXT_DAY = (
    "ts >= ($1::date::timestamp AT TIME ZONE 'UTC') AND ts < (($2::date + 2)::timestamp AT TIME ZONE 'UTC')"
)
# An api_request marks the neighbouring day within 1 h with a request_id (the identifier tier pairs across
# midnight that far), within 5 s without one (the fingerprint window), as at ingest.
_API_REQUEST_REACH = f"CASE WHEN request_id <> '' THEN {_GROUP_REACH} ELSE {_MATCH} END"
_USAGE_ROW_BITS = f"{_LOG} | {_USAGE} | {_SESSION_IF_ANY}"
# The rows that decide whether an interaction span is a turn mark its day within the turn window, as at ingest.
_TURN_LOG_KINDS_SQL = f"({', '.join(str(int(k)) for k in sorted(_TURN_LOG_KINDS))})"
# The neighbouring days are queued with the bits of the row's own day, and no day older than $4
# (today - raw retention; NULL without raw retention), like the days of the range itself.
# The subagents the calls on the range name, as ingest reads them: the day of each start is queued again wherever it
# lies. A Skill agent.tool.end names its fork through `skill_end_agent_id`. An agent call (AGENT_CALL_TOOLS) is a
# (session, tool_use_id): when any of its start, end, error or stop rows lies on the range, every agent id ANY row of
# that call carries (`carried_agent_ids`, the rows of other days included) is a name, as AGENT_CALL_DAYS_SQL marks it
# at ingest. The start is there for the same reason it is in agent_call_keys: on its own it names no agent, but a
# start landing on the range after an already-ingested stop or end (out of order, from an earlier day's row or a
# later batch) is what turns that call from unknown into resolved, and only requeuing its own tool_use_id's day makes
# that show up. The shape is plan-proof, as there: hook_events has an index on (session_id, ts) only, so each table
# is read once, by the sessions found (`= ANY`), into MATERIALIZED sets (the call rows, the starts) that the calls
# and the ids are joined to, never probed per call or per id: a probe scans the whole session each time, and the
# planner, which cannot size a CTE, picked it (4 s for a session of 11 000 rows and 200 calls, linear in the calls
# times the rows). The calls are matched by a semi join, not by a second `= ANY` over their tool_use_ids: an array
# built from a CTE is no constant, so it is no hashed lookup, and a linear scan of it per row took 40 s for 12 000
# calls.
_MARK_RANGE = f"""
WITH calls AS MATERIALIZED (
    SELECT DISTINCT session_id AS s, tool_use_id AS t FROM hook_events
    WHERE {_RANGE} AND session_id <> '' AND tool_use_id <> '' AND {is_claude_code()}
        AND ((event_type IN ({_literal(_TOOL_START)}, {_literal(_TOOL_END)}, {_literal(_TOOL_ERROR)})
              AND {agent_call_tool("tool_name")})
             OR event_type = {_literal(_SUBAGENT_STOP)})
), call_rows AS MATERIALIZED (
    SELECT c.session_id AS s, c.tool_use_id AS t, {carried_agent_ids("c")} AS ids
    FROM hook_events c
    WHERE c.session_id = ANY(ARRAY(SELECT DISTINCT s FROM calls)) AND c.tool_use_id <> '' AND {is_claude_code("c")}
        AND ((c.event_type = {_literal(_TOOL_END)} AND {agent_call_tool("c.tool_name")})
             OR c.event_type = {_literal(_SUBAGENT_STOP)})
), named AS MATERIALIZED (
    SELECT DISTINCT r.s, a.id
    FROM call_rows r CROSS JOIN LATERAL unnest(r.ids) AS a(id)
    WHERE a.id IS NOT NULL AND EXISTS (SELECT 1 FROM calls WHERE calls.s = r.s AND calls.t = r.t)
), named_starts AS MATERIALIZED (
    SELECT f.ts, f.session_id, f.agent_id FROM hook_events f
    WHERE f.session_id = ANY(ARRAY(SELECT DISTINCT s FROM named)) AND f.event_type = {_literal(_SUBAGENT_START)}
)
INSERT INTO rollup_dirty AS r (day, session_id, kinds)
SELECT day, session_id, bit_or(kinds) & $3 FROM (
    SELECT {_DAY_OF_TS} AS day, session_id, {_USAGE_ROW_BITS} AS kinds FROM usage_requests
    WHERE {_RANGE}
    UNION ALL
    SELECT {_neighbour_day(_GROUP_REACH)}, session_id, {_USAGE_ROW_BITS} FROM usage_requests
    WHERE {_RANGE}
    UNION ALL
    SELECT {_DAY_OF_TS}, session_id,
           {_LOG} | {_SESSION_IF_ANY} | CASE WHEN event_kind = {int(EventKind.API_REQUEST)} THEN {_USAGE} ELSE 0 END
             | CASE WHEN event_kind IN {_TURN_LOG_KINDS_SQL} AND session_id <> '' THEN {_SPANS} ELSE 0 END
    FROM log_events
    WHERE {_RANGE}
    UNION ALL
    SELECT {_neighbour_day(_TURN_WINDOW)}, session_id, {_SPANS} | {_SESSION_IF_ANY} FROM log_events
    WHERE {_RANGE} AND session_id <> '' AND event_kind IN {_TURN_LOG_KINDS_SQL}
    UNION ALL
    SELECT {_neighbour_day(_API_REQUEST_REACH)}, session_id, {_USAGE_ROW_BITS} FROM log_events
    WHERE {_RANGE} AND event_kind = {int(EventKind.API_REQUEST)}
    UNION ALL
    SELECT {_DAY_OF_TS}, session_id,
           {_DIMS} | {_SESSION}
             | CASE WHEN event_type IN ({_FALLBACK_HOOKS}) THEN {_SPANS} ELSE 0 END
             | CASE WHEN event_type = {_literal("agent.subagent.usage")} THEN {_USAGE} ELSE 0 END
             | CASE WHEN event_type = {_literal(_TOOL_END)} AND jsonb_typeof(attrs->'lines_added') = 'number'
                    THEN {_METRICS} ELSE 0 END
    FROM hook_events
    WHERE {_RANGE} AND session_id <> ''
    UNION ALL
    SELECT ((ts - interval '1 hour') AT TIME ZONE 'UTC')::date, session_id, {_SPANS} FROM hook_events
    WHERE {_RANGE_SHIFTED} AND session_id <> '' AND event_type IN ({_FALLBACK_HOOKS})
    UNION ALL
    SELECT {_neighbour_day("interval '1 hour'")}, session_id, {_SPANS} FROM hook_events
    WHERE {_RANGE} AND session_id <> '' AND {_SKILL_INITIATOR_HOOK}
    UNION ALL
    SELECT {_DAY_OF_TS} - 1, session_id, {_SPANS} FROM hook_events
    WHERE {_RANGE_AND_NEXT_DAY} AND session_id <> '' AND {_FINISHED_DISPATCH_HOOK}
    UNION ALL
    SELECT (f.ts AT TIME ZONE 'UTC')::date, f.session_id, {_SPANS}
    FROM hook_events e JOIN hook_events f ON f.session_id = e.session_id
        AND f.event_type = {_literal(_SUBAGENT_START)} AND f.agent_id = {skill_end_agent_id("e")}
    WHERE {_RANGE.replace("ts ", "e.ts ")} AND e.session_id <> '' AND e.event_type = {_literal(_TOOL_END)}
      AND e.tool_name = 'Skill'
    UNION ALL
    SELECT (f.ts AT TIME ZONE 'UTC')::date, f.session_id, {_SPANS}
    FROM named_starts f
    WHERE EXISTS (SELECT 1 FROM named WHERE named.s = f.session_id AND named.id = f.agent_id)
    UNION ALL
    SELECT (f.ts AT TIME ZONE 'UTC')::date, f.session_id, {_SPANS}
    FROM hook_events e JOIN hook_events f ON f.session_id = e.session_id
        AND f.event_type = {_literal(_SUBAGENT_START)} AND f.agent_id = e.agent_id AND f.ts > e.ts
    WHERE {_RANGE.replace("ts ", "e.ts ")} AND e.session_id <> '' AND e.event_type = {_literal(_SUBAGENT_START)}
      AND e.agent_id <> ''
    UNION ALL
    SELECT {_DAY_OF_TS} + 1, session_id, {_SPANS} FROM hook_events
    WHERE {_RANGE} AND session_id <> '' AND {_FINISHED_DISPATCH_HOOK} AND {_BEFORE_MIDNIGHT}
    UNION ALL
    SELECT {_neighbour_day(_TURN_WINDOW)}, session_id, {_SPANS} FROM hook_events
    WHERE {_RANGE} AND session_id <> '' AND event_type = {_literal(_PROMPT_SUBMIT)}
    UNION ALL
    SELECT {_DAY_OF_TS}, session_id, {_SPANS} | {_SESSION_IF_ANY} FROM spans
    WHERE {_RANGE}
    UNION ALL
    SELECT ((ts - interval '1 hour') AT TIME ZONE 'UTC')::date, session_id, {_SPANS} FROM spans
    WHERE {_RANGE_SHIFTED} AND span_kind IN {_ANY_SPAN_KIND}
    UNION ALL
    SELECT {_DAY_OF_TS} - 1, session_id, {_SPANS} FROM spans
    WHERE {_RANGE_AND_NEXT_DAY} AND span_kind = {_EXEC}
    UNION ALL
    SELECT {_DAY_OF_TS} + 1, session_id, {_SPANS} FROM spans
    WHERE {_RANGE} AND span_kind = {_EXEC} AND {_BEFORE_MIDNIGHT}
    UNION ALL
    SELECT {_neighbour_day("interval '1 hour'")}, session_id, {_SPANS} FROM spans
    WHERE {_RANGE} AND span_kind = {_TOOL} AND skill_name <> ''
    UNION ALL
    SELECT {_DAY_OF_TS}, agent_id, {_SESSION} FROM hook_events
    WHERE {_RANGE} AND {names_subagent_session()}
    UNION ALL
    SELECT {_DAY_OF_TS}, session_id, {_METRICS} | {_SESSION_IF_ANY} FROM metric_points
    WHERE {_RANGE}
) raw
WHERE raw.day BETWEEN '0001-01-01' AND '9999-12-31' AND ($4::date IS NULL OR raw.day >= $4::date)
GROUP BY 1, 2
HAVING bit_or(kinds) & $3 <> 0
ORDER BY 1, 2
ON CONFLICT (day, session_id) DO UPDATE
    SET kinds = r.kinds | EXCLUDED.kinds, version = r.version + 1"""  # noqa: S608 - code constants and trusted fragments; values are bound parameters


async def _day_model_names(
    conn: asyncpg.Connection, keys: list[asyncpg.Record], sessions: list[str]
) -> list[str] | None:
    """The raw model names of the day rows this batch rewrote, for the rates; None when there is none to price
    or the read failed (then the day pass is skipped: with a name missing from the rates a row would be frozen
    as unpriced). In a savepoint of its own: a failure must not abort the sort-key savepoint. The read is bounded by
    the refresh's client timeout; when it runs out the savepoint is rolled back and the read counts as failed."""
    if not any(k["kinds"] & _USAGE for k in keys):
        return None
    try:
        async with asyncio.timeout(_REFRESH_CLIENT_TIMEOUT_S), conn.transaction():
            rows = await conn.fetch(DAY_MODEL_NAMES_SQL, sessions)
    except Exception as exc:  # noqa: BLE001 - nothing here may fail the rollup; the error is logged
        logger.warning(f"cli_analytics: day rows not priced, their model names could not be read: {exc!r}")
        return None
    return [r["model_name"] for r in rows]


async def _price_day_rows(conn: asyncpg.Connection, rates: dict[str, ModelRates], meta_enabled: bool) -> None:
    """Store the cost of the day rows the batch rewrote (those still without a status), at the rates the group
    write used (a session's price meta for the models it lists, with the batch's switch `meta_enabled`). A nested
    savepoint, inside the sort-key one: a failure is logged and rolls back this statement only, so the group costs and
    the sort keys of the batch stay and stay stamped; the rows keep a NULL status and are priced live as before. The
    meta entries the bound sent back to the catalog are logged once for the batch, as counts."""
    params = {**rates_params(list(rates.values())), **meta_params(meta_enabled)}
    try:
        async with asyncio.timeout(_REFRESH_CLIENT_TIMEOUT_S), conn.transaction():
            row = await conn.fetchrow(DAY_PRICING_SQL, *(params[name] for name in DAY_PRICING_PARAMS))
    except Exception as exc:  # noqa: BLE001 - nothing here may fail the rollup; the error is logged
        logger.warning(f"cli_analytics: the cost of the rewritten day rows was not stored: {exc!r}")
        return
    if row is not None:
        warn_bounded(int(row["bounded_rows"] or 0), int(row["bounded_sessions"] or 0))


async def _price_unpriced_day_rows(
    conn: asyncpg.Connection, sessions: list[str], rates_for: RatesFor, meta_enabled: bool
) -> None:
    """Price the `unpriced` day rows of the batch's sessions that the rates price now, on whatever day (EPMCDME-18941).
    New tokens re-price a whole group, but the day pass prices the rewritten days only: an earlier day stored `unpriced`
    before its model was known would stay so next to a priced group, where the repair, which looks for `unpriced`
    groups, does not find it. A savepoint of its own, like `_price_day_rows`: a failure leaves the rows as they are."""
    try:
        async with asyncio.timeout(_REFRESH_CLIENT_TIMEOUT_S), conn.transaction():
            names = [r["model_name"] for r in await conn.fetch(UNPRICED_DAY_MODEL_NAMES_SQL, sessions)]
            rates = {name: r for name, r in rates_for(names).items() if r != ModelRates(r.model)} if names else {}
            if not rates:
                return
            params = {
                **rates_params(list(rates.values())),
                **meta_params(meta_enabled),
                "session_ids": sessions,
                "repair_models": list(rates),
            }
            await conn.fetch(UNPRICED_DAY_REPAIR_SQL, *(params[name] for name in UNPRICED_REPAIR_PARAMS))
    except Exception as exc:  # noqa: BLE001 - nothing here may fail the rollup; the error is logged
        logger.warning(f"cli_analytics: earlier unpriced day rows were not priced: {exc!r}")


class RollupRefresher:
    # The refresher's settings, the sweep's limits keyword-only.
    def __init__(  # noqa: PLR0913
        self,
        engine: AnalyticsPgEngine,
        batch_size: int,
        max_run_seconds: float = 120.0,
        raw_retention_days: int | None = None,
        clock: Callable[[], date] | None = None,
        lock_timeout_ms: int = _LOCK_TIMEOUT_MS,
        classify: Callable[[list[str]], str] | None = None,
        *,
        meta_reprice_budget_s: float = META_REPRICE_BUDGET_S,
        meta_reprice_batch: int = META_REPRICE_BATCH,
        meta_statement_timeout_ms: int = META_STATEMENT_TIMEOUT_MS,
        meta_lock_timeout_ms: int = META_LOCK_TIMEOUT_MS,
    ) -> None:
        """`raw_retention_days` enables dropping keys past raw retention; `clock` defaults to the database's date.

        `meta_reprice_*`, `meta_statement_timeout_ms`, `meta_lock_timeout_ms`: the price meta sweep's limits
        (`meta_reprice.MetaRepriceSweep`), run after every `refresh`.

        `classify` labels a session's delivery framework from its skill names (the service layer's
        classify_delivery_framework); without it session_dims.delivery_framework is not written.
        """
        self._engine = engine
        self._batch_size = batch_size
        self._max_run_seconds = max_run_seconds
        self._raw_retention_days = raw_retention_days
        self._clock = clock
        self._lock_timeout = f"SET LOCAL lock_timeout = {int(lock_timeout_ms)}"
        self._untouched: set[str] = set()  # sessions whose start day a failed mark left uncounted
        self._untouched_days: set[date] = set()  # start days a failed mark left uncounted (a session left them)
        # What the last mark of this batch wrote: cleared from the two sets above only once the batch commits
        # (`_commit_marks`), as a later statement of the batch can still roll the mark back.
        self._marked: tuple[set[str], set[date]] | None = None
        self._classify = classify
        self._rates: RatesFor | None = None
        self._rates_version: Callable[[], str] | None = None
        self._catch_up: CatchUpCatalog | None = None
        self._flagged = False  # the last step left keys to take one at a time
        self._drained = False  # the last step claimed a short batch: nothing else is due
        self.unpriced_repair = UnpricedRepair()
        self.meta_sweep = MetaRepriceSweep(
            budget_s=meta_reprice_budget_s,
            batch_size=meta_reprice_batch,
            statement_timeout_ms=meta_statement_timeout_ms,
            lock_timeout_ms=meta_lock_timeout_ms,
        )

    def set_rates(
        self,
        current_version: Callable[[], str] | None,
        rates: RatesFor | None,
        catch_up: CatchUpCatalog | None = None,
    ) -> None:
        """Hand in the current catalog rates version and the `RatesFor` callable the stored session sort keys are
        priced with (the service layer's catalog, so the repository never imports it). Without both the keys are not
        written and the reader computes them live. `catch_up`, when given, is asked by the repair of stored `unpriced`
        rows (`UnpricedRepair`, after the refresh, outside any transaction) with the names a batch priced nothing for,
        so `rates` prices a model added to LiteLLM since this pod loaded its catalog (EPMCDME-18941)."""
        self._rates_version = current_version
        self._rates = rates
        self._catch_up = catch_up

    async def claim(self, conn: asyncpg.Connection) -> list[asyncpg.Record]:
        """The oldest queued keys with their versions, read without locking them."""
        return await conn.fetch(_READ_KEYS, self._batch_size)

    async def recompute(self, conn: asyncpg.Connection, keys: list[asyncpg.Record]) -> int:
        """Recompute the keys' slices and release the keys not marked again meanwhile.

        Returns how many keys were recomputed. A batch PostgreSQL rejects for its data
        (_REJECTED_DATA) is split until the key at fault is alone, and that key is dropped. A
        batch that times out has its keys flagged to be taken one at a time; a key that times
        out alone is deferred or dropped (_TIMEOUT_STRIKES). Any other failure (connection lost,
        deadlock, lock timeout) propagates and the next run retries.
        """
        try:
            await self._recompute(conn, keys)
        except _REJECTED_DATA as exc:
            if len(keys) == 1:
                await self._drop(conn, keys[0], exc)
                return 0
            middle = len(keys) // 2
            return await self.recompute(conn, keys[:middle]) + await self.recompute(conn, keys[middle:])
        except asyncpg.exceptions.QueryCanceledError as exc:
            if len(keys) == 1:
                await self._timed_out(conn, keys[0], exc)
                return 0
            # One slow key then costs one more timeout, instead of one per halving.
            await conn.execute(_FLAG_ALONE, [k["day"] for k in keys], [k["session_id"] for k in keys])
            self._flagged = True
            return 0
        return len(keys)

    async def _touch_user_rollup_days(
        self,
        conn: asyncpg.Connection,
        keys: list[asyncpg.Record],
        time_budget: float,
        previous_days: Mapping[str, date | None] | None = None,
    ) -> None:
        """Count this recompute on the start day of every session of `keys` (`user_rollup_day_state.touched`), so the
        user rollup rebuilds the day: its own signature reads `session_dims` only and misses facts that leave the
        session row as it was. In a savepoint: the rollup is an optimisation of the reads, so a failure here (a lock
        wait behind the job's write of the day) must not abort the recompute; the sessions are counted with the next.
        `previous_days` maps a session of `keys` to its start day before the rewrite: a session whose start moved, or
        whose row is gone, also counts its previous day (the key day when it had none), as `session_dims` no longer
        shows it."""
        sessions = sorted({k["session_id"] for k in keys if k["session_id"]} | self._untouched)
        if not sessions and not self._untouched_days:
            return
        try:
            async with asyncio.timeout(time_budget), conn.transaction():
                extra: set[date] = set(self._untouched_days)
                if previous_days is not None:
                    current = await _start_days(conn, sorted(previous_days), statement_timeout=time_budget)
                    extra |= _days_left(previous_days, current, _key_days(keys))
                await touch_user_rollup_days(conn, sessions, sorted(extra), statement_timeout=time_budget)
            self._marked = (set(sessions), set(extra))  # cleared once the batch commits
        except Exception as exc:  # noqa: BLE001 - nothing here may fail the rollup; the error is logged
            self._marked = None
            self._untouched = set(sessions[:_MAX_UNTOUCHED])
            # The days the sessions had before the rewrite cannot be read again, so they are kept (a day marked for
            # nothing only costs a rebuild); a session without one leaves its key day.
            self._keep_days(keys, previous_days)
            logger.warning(f"cli_analytics: user rollup days not marked for {len(sessions)} session(s): {exc!r}")

    def _keep_days(self, keys: list[asyncpg.Record], previous_days: Mapping[str, date | None] | None) -> None:
        """Keep for the next mark the days a failed mark left uncounted: the previous start days when they were read,
        and every key day of a session without one (`previous_days` is None when the read failed: every session of
        `keys`)."""
        key_days = _key_days(keys)
        left: set[date] = set()
        for session_id in key_days if previous_days is None else previous_days:
            before = None if previous_days is None else previous_days[session_id]
            left |= {before} if before is not None else key_days.get(session_id, set())
        # The newest: an older day is not marked, and stays as it was until its next touch.
        kept = sorted(self._untouched_days | left)
        self._untouched_days = set(kept[-_MAX_UNTOUCHED:])

    def _commit_marks(self) -> None:
        """The batch committed: what its mark wrote is no longer owed, whatever a failed earlier mark had kept. The
        transaction `_recompute` opens is the outermost one: no caller wraps it (`refresh_batch` runs on the job's own
        connection; `test_a_batch_recomputes_every_family_then_releases_its_keys_in_one_transaction` counts them)."""
        if self._marked is not None:
            sessions, days = self._marked
            self._untouched -= sessions
            self._untouched_days -= days
            self._marked = None

    async def _recompute(self, conn: asyncpg.Connection, keys: list[asyncpg.Record]) -> None:
        timeout = _REFRESH_CLIENT_TIMEOUT_S
        self._marked = None
        async with conn.transaction():
            await conn.execute(_REFRESH_STATEMENT_TIMEOUT, timeout=timeout)
            await conn.execute(self._lock_timeout, timeout=timeout)
            await conn.execute(_CREATE_KEYS, timeout=timeout)
            await conn.execute(_CREATE_REQUESTS, timeout=timeout)
            await conn.execute(_CREATE_USAGE_OLD, timeout=timeout)
            key_sessions = sorted({k["session_id"] for k in keys if k["session_id"]})
            # No row lock: `started_at` is written only by this recompute (its `session_dims` upsert), and recomputes
            # run one at a time under the `rollup-refresher` advisory lock, so the day read here is the one the rewrite
            # leaves.
            # In a savepoint: the read only feeds the day mark, so a failure of it (a statement timeout) must not abort
            # the recompute of the claimed keys. The days the sessions had are then unknown: the current start days are
            # still marked, and the day a moved session left stays as it was until its next touch.
            found: dict[str, date | None] | None
            try:
                async with asyncio.timeout(timeout), conn.transaction():
                    found = await _start_days(conn, key_sessions, statement_timeout=timeout)
            except Exception as exc:  # noqa: BLE001 - the recompute goes on without the previous days
                logger.warning(
                    f"cli_analytics: previous start days of {len(key_sessions)} session(s) not read: {exc!r}"
                )
                self._keep_days(keys, None)  # their key days are marked with this batch's mark, or the next
                found = None
            # Only the sessions that had a row: one that never had any (session attributes only) has no day to leave,
            # and would otherwise read as a row that is gone, marking its key days on every recompute.
            previous_days = None if found is None else {s: found[s] for s in key_sessions if s in found}
            await conn.execute(
                _LOAD_KEYS,
                [k["day"] for k in keys],
                [k["session_id"] for k in keys],
                [k["kinds"] for k in keys],
                [k["version"] for k in keys],
                timeout=timeout,
            )
            await conn.execute(f"ANALYZE {_KEYS}", timeout=timeout)
            for statement in RECOMPUTE:
                await conn.execute(statement, timeout=timeout)
            # Last: feature_id and delivery_framework derive from what the SESSION statements wrote.
            sessions = sorted({k["session_id"] for k in keys if k["kinds"] & _SESSION_KEY_BITS and k["session_id"]})
            derived_names = await update_session_derived(conn, sessions, self._classify, timeout)
            # Also last: the activity facts read the day rows the statements above wrote, for every session of the keys.
            await derive_session_activity(conn, [k["session_id"] for k in keys], timeout)
            await self._write_sort_keys(conn, keys, derived_names, timeout)
            # late: its row locks are held to the commit
            await self._touch_user_rollup_days(conn, keys, timeout, previous_days)
            for statement in (_LOCK_CLAIMED_KEYS, _RELEASE_KEYS, _RESTAMP_KEYS):
                await conn.execute(statement, timeout=timeout)
        self._commit_marks()

    async def _write_sort_keys(
        self, conn: asyncpg.Connection, keys: list[asyncpg.Record], names: dict[str, list[str]], timeout: float
    ) -> None:
        """Also last: the stored sort keys read the day rows and the names written above, for the sessions of keys that
        carry a bit of any of them. A session whose names `update_session_derived` did not read (a usage-only key) has
        them read here, so a stored row never keeps names of a moved start."""
        sessions = sorted({k["session_id"] for k in keys if k["kinds"] & _SORT_KEY_BITS and k["session_id"]})
        if not sessions:
            return
        derived, error = False, None
        if self._rates is not None and self._rates_version is not None:
            try:
                # A savepoint: the stored keys are an optimisation of the reads, so a failure here (the catalog read,
                # the rates callable, a statement that times out) must not abort the rollup transaction nor cost a key
                # its retries.
                async with conn.transaction():
                    derived = await self._derive_sort_keys(conn, keys, sessions, names, timeout)
            except Exception as exc:  # noqa: BLE001 - nothing here may fail the rollup; the error is logged
                derived, error = False, exc
        if derived:
            return
        # The day rows of these sessions were just rewritten but their stored keys were not (a failure above, no
        # catalog yet, or a refresher built without rates, as the backfill command's): the readers trust a stamp, so
        # drop it. The sessions are then computed live (the set S) until the
        # maintenance job derives them. Deliberately not guarded: were this statement to fail, the transaction is
        # aborted anyway, and rolling the whole recompute back (the key is retried) leaves rows and stamps consistent,
        # which swallowing the error would not.
        await unstamp_session_sort_keys(conn, sessions, timeout)
        if error is not None:
            logger.warning(
                f"cli_analytics: the stored sort keys of {len(sessions)} sessions were not written, they are "
                f"unstamped until the maintenance job derives them: {type(error).__name__}: {error}"
            )

    async def _derive_sort_keys(
        self,
        conn: asyncpg.Connection,
        keys: list[asyncpg.Record],
        sessions: list[str],
        names: dict[str, list[str]],
        timeout: float,
    ) -> bool:
        """True when the keys of `sessions` were written."""
        version = self._rates_version()  # before the rates: see derive_session_sort_keys
        if version == EMPTY_RATES_VERSION:  # no catalog yet: zero costs under it would be trusted by the readers
            return False
        already_read = {k["session_id"] for k in keys if k["kinds"] & _SESSION_KEY_BITS}
        rest = [s for s in sessions if s not in already_read]
        all_names = {**await read_classifier_names(conn, rest, timeout), **names}
        day_names = await _day_model_names(conn, keys, sessions)
        async with asyncio.timeout(timeout):
            meta_enabled = await price_meta_enabled(conn)  # once for the batch: the groups and the day rows
        resolved: dict[str, ModelRates] = {}

        def rates_of(model_names: list[str]) -> dict[str, ModelRates]:
            resolved.update(self._rates(model_names))
            return resolved

        await derive_session_sort_keys(
            conn,
            sessions,
            all_names,
            rates_of,
            version,
            timeout,
            price_now=True,
            extra_names=day_names or (),
            meta_enabled=meta_enabled,
        )
        if day_names is not None:
            await _price_day_rows(conn, resolved, meta_enabled)
            await _price_unpriced_day_rows(conn, sessions, self._rates, meta_enabled)
        # For the repair after this refresh (EPMCDME-18941). Rolled back with the savepoint or not, a name is only a
        # candidate: the repair finds what is stored.
        self.unpriced_repair.note(unpriced_names(resolved))
        return True

    async def _timed_out(self, conn: asyncpg.Connection, key: asyncpg.Record, error: Exception) -> None:
        timeouts = key["timeouts"] + 1  # in a row: a recompute in time resets them
        if timeouts >= _TIMEOUT_STRIKES:
            await self._drop(conn, key, error)
            return
        delay_s = timeouts * _DEFER_STEP_S
        await conn.execute(_DEFER_KEY, key["day"], key["session_id"], float(_DEFER_STEP_S))
        logger.warning(
            f"cli_analytics: recomputing rollup key day={key['day']} session_id={key['session_id']!r} timed out "
            f"({timeouts} of {_TIMEOUT_STRIKES} in a row); it is retried in {delay_s // 60} minutes"
        )

    async def _drop(self, conn: asyncpg.Connection, key: asyncpg.Record, error: Exception) -> None:
        status = await conn.execute(_DROP_KEY, key["day"], key["session_id"])
        if int(status.rsplit(" ", 1)[-1]):
            logger.error(
                f"cli_analytics: dropped rollup key day={key['day']} session_id={key['session_id']!r}; "
                f"its rollups stay as they were because its data cannot be recomputed: {error}"
            )

    async def _drop_expired_keys(self, conn: asyncpg.Connection) -> None:
        if self._raw_retention_days is None:
            return
        today = self._clock() if self._clock else await conn.fetchval(TODAY_UTC_SQL)
        cutoff = today - timedelta(days=self._raw_retention_days)
        dropped = int((await conn.execute(_DROP_EXPIRED_KEYS, cutoff)).rsplit(" ", 1)[-1])
        if dropped:
            logger.warning(
                f"cli_analytics: dropped {dropped} rollup keys of days before {cutoff}, past raw retention; "
                "their rollups are kept as they are"
            )

    async def refresh_batch(self, conn: asyncpg.Connection) -> int:
        """Recompute the next due work: a key to take alone if any, else a batch; returns how
        many keys were recomputed. A key taken alone is released, deferred or dropped, so the
        queue moves even when every recompute runs out of time."""
        self._flagged = False
        key = await conn.fetchrow(_READ_ALONE_KEY)
        if key is not None:
            return await self.recompute(conn, [key])
        keys = await self.claim(conn)
        self._drained = len(keys) < self._batch_size
        return await self.recompute(conn, keys) if keys else 0

    async def refresh(self, conn: asyncpg.Connection | None = None) -> int:
        """Work the queue down for at most `max_run_seconds`; returns how many keys were recomputed.

        Runs on `conn` when given (the connection holding the job's advisory lock), so the
        job needs one pooled connection, not two.
        """
        if conn is None:
            async with self._engine.acquire() as acquired:
                return await self.refresh(acquired)
        started = time.monotonic()
        deadline = started + self._max_run_seconds
        total = 0
        await self._drop_expired_keys(conn)
        while True:
            self._drained = False
            total += await self.refresh_batch(conn)  # at least one step, whatever the time
            if self._drained and not self._flagged:
                break  # a short batch: nothing else is due
            if time.monotonic() > deadline:
                break
        if total:
            logger.debug("cli_analytics: refreshed %d rollup keys in %.2fs", total, time.monotonic() - started)
        if self._rates is not None and self._rates_version is not None:
            await self.unpriced_repair.after_refresh(conn, self._rates, self._rates_version(), self._catch_up)
            await self.meta_sweep.after_refresh(conn, self._noting_rates, self._rates_version())
        return total

    def _noting_rates(self, names: Iterable[str]) -> Mapping[str, ModelRates]:
        """The rates for the price meta sweep. It re-prices every row of a session, so a repaired row whose fetched
        rate has expired goes back to `unpriced`: its name is noted, and the repair takes it up again."""
        resolved = self._rates(names)
        self.unpriced_repair.note(unpriced_names(resolved))
        return resolved

    async def _reprice_meta_sessions(
        self, conn: asyncpg.Connection, *, budget_s: float, batch_size: int
    ) -> MetaRepriceResult:
        """One run of the price meta sweep with the refresher's rates (`MetaRepriceSweep.run`)."""
        if self._rates is None or self._rates_version is None:
            return MetaRepriceResult()
        return await self.meta_sweep.run(
            conn, self._noting_rates, self._rates_version(), budget_s=budget_s, batch_size=batch_size
        )

    async def mark_dirty(
        self, first_day: date, last_day: date, conn: asyncpg.Connection | None = None, mask: int = _ALL_BITS
    ) -> int:
        """Queue every (day, session) with raw data in [first_day, last_day] for recomputation.

        Only the bits of `mask` (a plain int) are queued, and no day older than today - raw retention:
        the refresher would drop such keys with a WARNING, and rebuild the long-term tables from nothing.

        One day per statement, each with the refresh time budget: a multi-week range in one
        statement would outlast a dashboard's limit and queue nothing.
        """
        if conn is None:
            async with self._engine.acquire() as acquired:
                return await self.mark_dirty(first_day, last_day, acquired, mask)
        marked = 0
        day = first_day
        earliest: date | None = None  # neither a day of the range nor a neighbouring day is older
        if self._raw_retention_days is not None:
            today = self._clock() if self._clock else await conn.fetchval(TODAY_UTC_SQL)
            earliest = today - timedelta(days=self._raw_retention_days)
            day = max(day, earliest)
        # stepping by offset: a step past the range's last day overflows on 9999-12-31
        for offset in range((last_day - day).days + 1):
            async with conn.transaction():
                await conn.execute(_REFRESH_STATEMENT_TIMEOUT, timeout=_REFRESH_CLIENT_TIMEOUT_S)
                status = await conn.execute(
                    _MARK_RANGE,
                    day + timedelta(days=offset),
                    day + timedelta(days=offset),
                    int(mask),
                    earliest,
                    timeout=_REFRESH_CLIENT_TIMEOUT_S,
                )
            marked += int(status.rsplit(" ", 1)[-1])
        return marked

    async def backlog(self, conn: asyncpg.Connection | None = None) -> tuple[int, float | None]:
        """Queued keys and the age in seconds of the oldest one (for monitoring)."""
        if conn is None:
            async with self._engine.acquire() as acquired:
                return await self.backlog(acquired)
        row = await conn.fetchrow(
            "SELECT count(*) AS n, extract(epoch FROM clock_timestamp() - min(marked_at)) AS age FROM rollup_dirty"
        )
        return int(row["n"]), (float(row["age"]) if row["age"] is not None else None)


# The dirty bits that trigger each RECOMPUTE statement (not the family that owns the table), keyed by
# target table. A table with differently gated statements has one entry per statement,
# `<table>/<qualifier>`. test_rollups.py checks every statement's gate against its entry.
_TRIGGER_BITS: dict[str, int] = {
    "_cli_requests": _LOG | _USAGE,  # the per-recompute requests of cost_daily and session_usage*
    "cost_daily": _LOG,
    "_cli_session_usage_old": _USAGE,  # the copy of the old day costs before the session_usage rebuild
    "session_usage": _USAGE,
    "session_usage_hourly": _USAGE,
    "lines_daily": _METRICS | _SPANS,
    "active_time_daily": _METRICS,
    "turns_daily": _SPANS,
    "tool_facts_daily": _SPANS,
    "session_files_daily": _SPANS,
    "invocations_hourly/spans": _SPANS,  # the DELETE of kinds 1-3
    "invocations_hourly/commands": _LOG,  # the DELETE of kind 4
    "invocations_hourly": _SPANS | _LOG,  # the INSERT of all four kinds
    "session_skills": _LOG,
    "session_dims/dimensions": _DIMS,  # the DIMENSIONS upsert (writes started_at)
    "session_dims/session": _LOG | _SPANS | _METRICS | _SESSION,  # the SESSION upsert
    "subagent_invocations": _LOG | _SPANS | _METRICS | _SESSION,  # the SESSION upsert
}
