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

"""Rehearsal of the MCP-rows migrations on a synthetic copy of production size (EPMCDME-16490, EPMCDME-16640).

Run it by hand against any scratch Postgres; it is not a test and nothing collects it. It creates its own throwaway
schema, seeds the pre-migration state (assistants, skills, workflows, catalogue, version snapshots), runs the real
revision code `c3a9f1e5b7d2` then `e4c1a7b9d2f6` (upgrade, downgrade, upgrade, all revisions of a step in one
transaction like alembic does) and checks the result against an independent Python calculation made from the
seed. It prints a Markdown report; the exit code is 1 when any check fails.

    PG_URL=postgresql://user:pw@host:5432/db poetry run python scripts/mcp_rows_migration_rehearsal/run.py \
        [--assistant-entries 12600] [--skill-entries 421] [--workflows 129] [--configs 150] [--seed 1] \
        [--report report.md] [--keep-schema]

`--pg-url` defaults to TEST_LOCAL_PG_URL, then PG_URL. The synthetic data proves the backfill is lossless and gives
timings at the audited size; it says nothing about the shape of real production data (see README.md).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
import random
import re
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text

ROOT = Path(__file__).resolve().parents[2]
VERSIONS_DIR = ROOT / "src" / "external" / "alembic" / "versions"
ROWS_REVISION = "e4c1a7b9d2f6"
WORKFLOW_REVISION = "c3a9f1e5b7d2"
DEDICATED_KEYS = ("name", "enabled", "use_custom_config", "mcp_config_id", "config")
ASSETS = (("assistants", "assistant_mcp_servers", "assistant_id"), ("skills", "skill_mcp_servers", "skill_id"))
# Shares of the seed that take a rarer shape (the rest is the common one).
P_ALLOW_USER_CONTEXT = 0.3
P_DYNAMIC_VALUES = 0.1
P_CONFIG_ABSENT = 0.25
P_HALF = 0.5
P_EXPLICIT_NOT_CUSTOM = 0.3
P_MALFORMED_WORKFLOW = 0.03
JSON_NULL = "__json_null__"  # marker for a stored JSON null (a Python None is SQL NULL, or JSON null on skills)

PRE_STATE = """
CREATE TABLE mcp_configs (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, usage_count INTEGER NOT NULL);
CREATE TABLE assistants (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, mcp_servers JSONB);
CREATE TABLE skills (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, mcp_servers JSONB NOT NULL DEFAULT '[]');
CREATE TABLE assistant_configurations (id VARCHAR PRIMARY KEY, assistant_id VARCHAR NOT NULL, mcp_servers JSONB);
CREATE TABLE workflows (id VARCHAR PRIMARY KEY, assistants JSONB, tools JSONB);
"""

SNAPSHOT_HASH_SQL = "SELECT md5(string_agg(id || mcp_servers::text, '' ORDER BY id)) FROM assistant_configurations"


# ---------------------------------------------------------------------------------------------------------------
# Seed: entries as stored JSON, mixed clean and dirty
# ---------------------------------------------------------------------------------------------------------------


@dataclass
class Catalogue:
    live: list[str]
    gone: list[str]


def _payload(rng: random.Random, name: str) -> dict:
    """A realistic-width entry body: every field the model stores besides the five dedicated keys."""
    return {
        "description": f"MCP server {name} " + "x" * rng.randint(20, 120),
        "allow_user_context": rng.random() < P_ALLOW_USER_CONTEXT,
        "mcp_connect_url": "http://mcp-connect:3000",
        "tools_tokens_size_limit": rng.choice([None, 1000, 4000]),
        "command": "npx",
        "arguments": "-y @scope/" + name,
        "settings": {"env": {"TOKEN": "t" * rng.randint(8, 40)}, "headers": {"X-Id": uuid.uuid4().hex}},
        "integration_alias": rng.choice([None, "alias-a", "alias-b"]),
        "resolve_dynamic_values_in_arguments": rng.random() < P_DYNAMIC_VALUES,
        "tools": [f"tool_{i}" for i in range(rng.randint(0, 6))],
    }


def _config(rng: random.Random) -> dict | None:
    if rng.random() < P_CONFIG_ABSENT:
        return rng.choice([None, {}])  # absent-like: stored as NULL by the backfill
    return {"command": "npx", "args": ["-y", "pkg"], "env": {"A": "1", "B": uuid.uuid4().hex[:8]}}


ENTRY_KINDS = (
    ("link_live", 60),
    ("link_live_flag_forms", 4),
    ("disabled_live", 7),
    ("custom_live", 8),
    ("custom_no_id", 5),
    ("custom_gone", 4),
    ("link_gone", 3),
    ("disabled_gone", 2),
    ("invalid", 2),
    ("duplicate", 3),
)


def make_entry(rng: random.Random, kind: str, cat: Catalogue, previous: list) -> object:  # noqa: PLR0912 - one branch per entry kind
    name = f"srv-{rng.randint(0, 99999)}"
    entry = {"name": name, **_payload(rng, name)}
    config = _config(rng)
    if config is not None or rng.random() < P_HALF:
        entry["config"] = config
    live, gone = rng.choice(cat.live), rng.choice(cat.gone)
    if kind == "link_live":
        entry["mcp_config_id"] = live
        if rng.random() < P_HALF:
            entry["enabled"] = True
        if rng.random() < P_EXPLICIT_NOT_CUSTOM:
            entry["use_custom_config"] = False
    elif kind == "link_live_flag_forms":
        entry.update(mcp_config_id=live, enabled=rng.choice(["true", "yes", 1, "on", "T"]), use_custom_config="no")
    elif kind == "disabled_live":
        entry.update(mcp_config_id=live, enabled=rng.choice([False, "false", 0, "off", "N"]))
    elif kind == "custom_live":
        entry.update(mcp_config_id=live, use_custom_config=rng.choice([True, "true", 1]))
    elif kind == "custom_no_id":
        entry.update(mcp_config_id=rng.choice([None, ""]), use_custom_config=True)
    elif kind == "custom_gone":
        entry.update(mcp_config_id=gone, use_custom_config=True)
    elif kind == "link_gone":
        entry["mcp_config_id"] = gone
    elif kind == "disabled_gone":
        entry.update(mcp_config_id=gone, enabled=False)
    elif kind == "invalid":
        without_name = {k: v for k, v in entry.items() if k != "name"}
        return rng.choice(
            [
                without_name,
                "not-an-object",
                None,
                {**entry, "mcp_config_id": live, "enabled": "maybe"},
                {**entry, "name": 42},
            ]
        )
    elif kind == "duplicate" and previous:
        return json.loads(json.dumps(previous[-1]))
    else:
        entry["mcp_config_id"] = live
    return entry


def make_asset_values(rng: random.Random, target_entries: int, cat: Catalogue, non_array_share: float) -> list:
    """Per-asset stored values until about `target_entries` entries exist; a few assets hold a non-array value."""
    kinds, weights = zip(*ENTRY_KINDS, strict=True)
    out: list = []
    total = 0
    while total < target_entries:
        roll = rng.random()
        if roll < non_array_share:
            out.append(rng.choice([None, JSON_NULL, {}, "scalar", 5]))
        elif roll < non_array_share + 0.15:
            out.append([])
        else:
            entries: list = []
            for _ in range(min(max(1, int(rng.expovariate(0.4))), 25)):
                entries.append(make_entry(rng, rng.choices(kinds, weights)[0], cat, entries))
            out.append(entries)
            total += len(entries)
    return out


def make_workflows(rng: random.Random, count: int, cat: Catalogue) -> list[tuple[str, object, object]]:
    def server() -> dict:
        pick = rng.choices(
            ["link", "disabled", "custom_live", "custom_gone", "link_gone", "no_id"], [50, 8, 8, 5, 6, 6]
        )[0]
        out: dict = {"name": f"srv-{rng.randint(0, 999)}"}
        if pick == "link":
            out["mcp_config_id"] = rng.choice(cat.live)
        elif pick == "disabled":
            out.update(mcp_config_id=rng.choice(cat.live), enabled=False)
        elif pick == "custom_live":
            out.update(mcp_config_id=rng.choice(cat.live), use_custom_config=True)
        elif pick == "custom_gone":
            out.update(mcp_config_id=rng.choice(cat.gone), use_custom_config=True)
        elif pick == "link_gone":
            out["mcp_config_id"] = rng.choice(cat.gone)
        return out

    rows: list[tuple[str, object, object]] = []
    for i in range(count):
        wid = f"wf-{i:05d}"
        if rng.random() < P_MALFORMED_WORKFLOW:
            rows.append((wid, rng.choice([None, "oops", {}]), rng.choice([None, {}, "x"])))
            continue
        nodes = [
            {
                "id": rng.choice([f"n{j}", None]) if j else f"n{j}",
                "assistant_id": rng.choice([None, "ref-assistant"]),
                "mcp_servers": [server() for _ in range(rng.randint(0, 3))],
            }
            for j in range(rng.randint(0, 3))
        ]
        tools = [{"id": f"t{j}", "mcp_server": rng.choice([None, server()])} for j in range(rng.randint(0, 3))]
        rows.append((wid, nodes, tools))
    return rows


# ---------------------------------------------------------------------------------------------------------------
# Independent expectation, computed from the seed in Python (no migration code is used)
# ---------------------------------------------------------------------------------------------------------------

_TRUE = {"1", "true", "t", "y", "yes", "on"}
_FALSE = {"0", "false", "f", "n", "no", "off"}


def lax_bool(value):
    """The bool forms the old pydantic column read; None when the value is none of them."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return {1: True, 0: False}.get(value)
    if isinstance(value, str):
        low = value.lower()
        return True if low in _TRUE else False if low in _FALSE else None
    return None


@dataclass
class Expected:
    entries: int = 0
    invalid: int = 0
    dropped: int = 0
    id_cleared: int = 0
    non_array: int = 0
    rows: dict = field(default_factory=dict)  # (asset id, position) -> (name, enabled, custom, cid, options, config)
    kept_json: dict = field(default_factory=dict)  # asset id -> the JSON list a downgrade rebuilds
    used_by: dict = field(default_factory=lambda: defaultdict(set))  # config id -> {asset ids using it}


def expect_assets(values: dict[str, object], live: set[str]) -> Expected:
    exp = Expected()
    for asset_id, value in values.items():
        if not isinstance(value, list):
            if value is not None and value != JSON_NULL:
                exp.non_array += 1
            exp.kept_json[asset_id] = []
            continue
        kept = []
        for position, elem in enumerate(value):
            exp.entries += 1
            name_ok = isinstance(elem, dict) and isinstance(elem.get("name"), str)
            enabled = lax_bool(elem["enabled"]) if name_ok and "enabled" in elem else True
            custom = lax_bool(elem["use_custom_config"]) if name_ok and "use_custom_config" in elem else False
            if not name_ok or enabled is None or custom is None:
                exp.invalid += 1
                continue
            cid = elem.get("mcp_config_id")
            cid = cid if isinstance(cid, str) and cid else None
            missing = cid is not None and cid not in live
            if missing and not custom:
                exp.dropped += 1
                continue
            if missing:
                exp.id_cleared += 1
                cid = None
            cfg = elem.get("config")
            config = None if cfg in (None, {}) else cfg
            options = {k: v for k, v in elem.items() if k not in DEDICATED_KEYS}
            exp.rows[(asset_id, position)] = (elem["name"], enabled, custom, cid, options, config)
            kept.append(
                {
                    **options,
                    "name": elem["name"],
                    "enabled": enabled,
                    "use_custom_config": custom,
                    "mcp_config_id": cid,
                    "config": config,
                }
            )
            if enabled and cid:
                exp.used_by[cid].add(asset_id)
        exp.kept_json[asset_id] = kept
    return exp


def _json_text(value):
    """A string column value is read as JSON text; text that is no JSON counts as no value."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def expect_workflows(workflows: list, live: set[str]) -> tuple[list[tuple], dict, int]:
    """Projection rows (workflow, kind, node id, position, config id, enabled, custom), workflows using each config,
    and the number of malformed workflows."""
    rows: list[tuple] = []
    malformed = 0

    def add(wid, kind, node_id, position, entry):
        if not isinstance(entry, dict):
            return
        enabled = entry.get("enabled", True) is not False
        custom = bool(entry.get("use_custom_config", False))
        cid = entry.get("mcp_config_id")
        cid = cid if isinstance(cid, str) and cid else None
        if cid and cid not in live:
            if not custom:
                return
            cid = None
        rows.append((wid, kind, node_id, position, cid, enabled, custom))

    for wid, raw_assistants, raw_tools in workflows:
        # the revision tolerates JSON stored as a string
        assistants, tools = _json_text(raw_assistants), _json_text(raw_tools)
        if not (isinstance(assistants, list | None) and isinstance(tools, list | None)):
            malformed += 1
        for node in assistants if isinstance(assistants, list) else []:
            servers = node.get("mcp_servers") if isinstance(node, dict) else None
            for position, entry in enumerate(servers if isinstance(servers, list) else []):
                add(wid, "assistant", node.get("id") or None, position, entry)
        for node in tools if isinstance(tools, list) else []:
            if isinstance(node, dict):
                add(wid, "tool", node.get("id") or None, 0, node.get("mcp_server"))
    usage: dict = defaultdict(set)
    for wid, _, _, _, cid, enabled, _ in rows:
        if enabled and cid:
            usage[cid].add(wid)
    return sorted(rows, key=lambda r: (r[0], r[1], r[2] or "", r[3])), usage, malformed


# ---------------------------------------------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------------------------------------------


def load_revision(revision: str):
    (path,) = VERSIONS_DIR.glob(f"{revision}_*.py")
    spec = importlib.util.spec_from_file_location(f"rehearsal_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_in_one_transaction(engine, *fns) -> float:
    """Run the steps in ONE transaction: `env.py` has no `transaction_per_migration`, so alembic does the same."""
    start = time.perf_counter()
    with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
        for fn in fns:
            fn()
    return time.perf_counter() - start


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())

    def take(self, prefix: str) -> list[str]:
        found = [m for m in self.messages if m.startswith(prefix)]
        self.messages = [m for m in self.messages if not m.startswith(prefix)]
        return found


def stored(value, nullable: bool) -> str | None:
    """The JSON text a seed value is stored as; None is SQL NULL where the column allows it, else JSON null."""
    if value is None:
        return None if nullable else "null"
    return "null" if value == JSON_NULL else json.dumps(value)


def seed(engine, rng, args, cat: Catalogue):
    a_values = {f"a-{i:06d}": v for i, v in enumerate(make_asset_values(rng, args.assistant_entries, cat, 0.015))}
    s_values = {f"s-{i:06d}": v for i, v in enumerate(make_asset_values(rng, args.skill_entries, cat, 0.015))}
    workflows = make_workflows(rng, args.workflows, cat)
    with engine.begin() as conn:
        conn.execute(text(PRE_STATE))
        conn.execute(
            text("INSERT INTO mcp_configs VALUES (:id, :id, :u)"),
            [{"id": c, "u": rng.randint(0, 400)} for c in cat.live],
        )
        conn.execute(
            text("INSERT INTO assistants VALUES (:id, :id, CAST(:v AS jsonb))"),
            [{"id": k, "v": stored(v, True)} for k, v in a_values.items()],
        )
        conn.execute(
            text("INSERT INTO skills VALUES (:id, :id, CAST(:v AS jsonb))"),
            [{"id": k, "v": stored(v, False)} for k, v in s_values.items()],
        )
        snapshots = [(k, v) for k, v in list(a_values.items())[:3000] if isinstance(v, list)]
        conn.execute(
            text("INSERT INTO assistant_configurations VALUES (:id, :a, CAST(:v AS jsonb))"),
            [{"id": f"v-{i:06d}", "a": k, "v": json.dumps(v)} for i, (k, v) in enumerate(snapshots)],
        )
        conn.execute(
            text("INSERT INTO workflows VALUES (:id, CAST(:a AS jsonb), CAST(:t AS jsonb))"),
            [{"id": w, "a": stored(a, True), "t": stored(t, True)} for w, a, t in workflows],
        )
    return a_values, s_values, workflows


def fetch_rows(engine, table, fk) -> dict:
    sql = f"SELECT {fk}, position, name, enabled, use_custom_config, mcp_config_id, options, config FROM {table}"  # noqa: S608 - fixed table names
    with engine.connect() as conn:
        return {(r[0], r[1]): tuple(r[2:]) for r in conn.execute(text(sql))}


def fetch_usage_counts(engine, table, fk) -> dict:
    sql = (
        f"SELECT mcp_config_id, count(DISTINCT {fk}) FROM {table}"  # noqa: S608 - fixed table names
        " WHERE enabled AND mcp_config_id IS NOT NULL GROUP BY 1"
    )
    with engine.connect() as conn:
        return {r[0]: r[1] for r in conn.execute(text(sql))}


def fetch_workflow_rows(engine) -> list[tuple]:
    sql = (
        "SELECT workflow_id, node_kind, node_id, position, mcp_config_id, enabled, use_custom_config"
        " FROM workflow_mcp_servers"
    )
    with engine.connect() as conn:
        rows = [tuple(r) for r in conn.execute(text(sql))]
    return sorted(rows, key=lambda r: (r[0], r[1], r[2] or "", r[3]))


def scalar(engine, sql, **params):
    with engine.connect() as conn:
        return conn.execute(text(sql), params).scalar()


def columns(engine, table) -> set[str]:
    sql = "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = :t"
    with engine.connect() as conn:
        return {r[0] for r in conn.execute(text(sql), {"t": table})}


# ---------------------------------------------------------------------------------------------------------------
# Checks and report
# ---------------------------------------------------------------------------------------------------------------


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    checks: list[tuple[str, bool, str]] = field(default_factory=list)

    @property
    def failures(self) -> list[tuple[str, bool, str]]:
        return [c for c in self.checks if not c[1]]

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append((name, ok, detail))


def diff_dicts(actual: dict, expected: dict, limit: int = 3) -> str:
    keys = [k for k in set(actual) | set(expected) if actual.get(k) != expected.get(k)]
    shown = "; ".join(f"{k}: got {actual.get(k)!r} want {expected.get(k)!r}" for k in sorted(keys, key=str)[:limit])
    return f"{len(keys)} differ. {shown}" if keys else ""


def parse_counts(message: str) -> dict:
    return {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", message)}


def check_upgrade(report, engine, capture, label, exp, wf_rows, wf_usage, wf_malformed, workflow_count):  # noqa: PLR0913 - one call site, a bundle would only add indirection
    messages = capture.take("MCP rows backfill")
    for (asset, rows_table, fk), message in zip(ASSETS, messages, strict=False):
        e, got = exp[asset], parse_counts(message)
        want = {
            "entries": e.entries,
            "inserted": len(e.rows),
            "dropped": e.dropped,
            "id_cleared": e.id_cleared,
            "invalid_skipped": e.invalid,
            "non_array_assets": e.non_array,
        }
        report.check(f"{label}: {asset} backfill log line matches the seed {want}", got == want, f"log says {got}")
        actual = fetch_rows(engine, rows_table, fk)
        report.check(f"{label}: {asset} rows equal the expected rows", actual == e.rows, diff_dicts(actual, e.rows))
        counts = fetch_usage_counts(engine, rows_table, fk)
        want_counts = {c: len(a) for c, a in e.used_by.items()}
        report.check(
            f"{label}: {asset} usage count per config equals the seed's",
            counts == want_counts,
            diff_dicts(counts, want_counts),
        )
    report.check(f"{label}: both asset backfills logged", len(messages) == len(ASSETS), f"{len(messages)} lines")
    wf_logged = [parse_counts(m) for m in capture.take("workflow_mcp_servers backfill")]
    want_log = {"workflows": workflow_count, "rows_inserted": len(wf_rows), "malformed_skipped": wf_malformed}
    report.check(
        f"{label}: workflow backfill log line matches the seed {want_log}", wf_logged == [want_log], f"log {wf_logged}"
    )
    actual_wf = fetch_workflow_rows(engine)
    report.check(
        f"{label}: workflow rows equal the expected rows",
        actual_wf == wf_rows,
        f"{len(actual_wf)} rows vs {len(wf_rows)}",
    )
    counts = fetch_usage_counts(engine, "workflow_mcp_servers", "workflow_id")
    want_counts = {c: len(w) for c, w in wf_usage.items()}
    report.check(
        f"{label}: workflow usage count per config equals the seed's",
        counts == want_counts,
        diff_dicts(counts, want_counts),
    )
    report.check(
        f"{label}: JSON columns and usage_count are gone",
        not ({"mcp_servers"} & (columns(engine, "assistants") | columns(engine, "skills")))
        and "usage_count" not in columns(engine, "mcp_configs"),
    )
    capture.messages.clear()


def render(report, args, timings, sizes, exp, n_assets, wf_rows, wf_usage, workflow_count, schema) -> None:  # noqa: PLR0913 - one call site
    out = report.lines
    out.append("## MCP rows migration rehearsal (synthetic copy)")
    out.append("")
    out.append(
        f"Seed {args.seed}: ~{args.assistant_entries} assistant entries, ~{args.skill_entries} skill entries, "
        f"{workflow_count} workflows, {args.configs} live catalogue entries plus 20 deleted ids. "
        f"Scratch schema `{schema}`. Synthetic data: counts are exact, timings are indicative."
    )
    out.append("")
    out.append("### Seed and what the delete rule did")
    out.append("")
    out.append("| Table | Assets | Entries | Stored rows | Dropped | Id cleared | Invalid skipped | Non-array assets |")
    out.append("|---|---|---|---|---|---|---|---|")
    for asset, e in exp.items():
        out.append(
            f"| {asset} | {n_assets[asset]} | {e.entries} | {len(e.rows)} | {e.dropped} | {e.id_cleared} | "
            f"{e.invalid} | {e.non_array} |"
        )
    out.append("")
    pairs = sum(len(w) for w in wf_usage.values())
    out.append(
        f"Distinct (asset, config) pairs with an enabled entry, custom copies included: assistants "
        f"{sum(len(a) for a in exp['assistants'].used_by.values())}, skills "
        f"{sum(len(a) for a in exp['skills'].used_by.values())}. Workflows: {len(wf_rows)} projection rows, "
        f"{pairs} distinct (workflow, config) pairs."
    )
    out.append("")
    out.append("### Timings (each step is one transaction, as alembic runs it)")
    out.append("")
    out.append("| Step | Seconds |")
    out.append("|---|---|")
    for step, seconds in timings.items():
        out.append(f"| {step} | {seconds:.2f} |")
    out.append("")
    out.append("Table sizes after the first upgrade: " + ", ".join(f"{t} {s / 1024:.0f} kB" for t, s in sizes.items()))
    out.append("")
    out.append("### Checks")
    out.append("")
    for name, ok, detail in report.checks:
        out.append(f"- {'PASS' if ok else 'FAIL'}: {name}" + ("" if ok else f" ({detail})"))
    out.append("")
    out.append(f"**Result: {'FAIL' if report.failures else 'PASS'}** ({len(report.checks)} checks)")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pg-url", default=os.environ.get("TEST_LOCAL_PG_URL") or os.environ.get("PG_URL"))
    parser.add_argument(
        "--assistant-entries", type=int, default=12600, help="MCP entries in assistants (audit: ~12.6k)"
    )
    parser.add_argument("--skill-entries", type=int, default=421, help="MCP entries in skills (audit: 421)")
    parser.add_argument("--workflows", type=int, default=129, help="workflows (audit: 129 workflow/config pairs)")
    parser.add_argument("--configs", type=int, default=150, help="catalogue entries that still exist")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--report", help="also write the Markdown report to this file")
    parser.add_argument("--keep-schema", action="store_true", help="do not drop the scratch schema at the end")
    args = parser.parse_args()
    if not args.pg_url:
        parser.error("no database: pass --pg-url or set TEST_LOCAL_PG_URL / PG_URL")
    return args


def rehearse(engine, args, schema, capture) -> Report:
    report = Report()
    timings: dict[str, float] = {}
    rng = random.Random(args.seed)  # noqa: S311 - a seeded generator is the point: the seed data is reproducible
    cat = Catalogue(live=[f"cfg-{i:04d}" for i in range(args.configs)], gone=[f"gone-{i:03d}" for i in range(20)])
    start = time.perf_counter()
    a_values, s_values, workflows = seed(engine, rng, args, cat)
    timings["seed (not a migration step)"] = time.perf_counter() - start
    live = set(cat.live)
    exp = {"assistants": expect_assets(a_values, live), "skills": expect_assets(s_values, live)}
    wf_rows, wf_usage, wf_malformed = expect_workflows(workflows, live)
    snapshots_before = scalar(engine, SNAPSHOT_HASH_SQL)
    rows_rev, wf_rev = load_revision(ROWS_REVISION), load_revision(WORKFLOW_REVISION)

    def upgrade(n: int) -> None:
        # Chain order: the workflow revision first, the revision with the column drops last, all in one transaction.
        timings[f"upgrade {n}: {WORKFLOW_REVISION} then {ROWS_REVISION} (one transaction)"] = run_in_one_transaction(
            engine, wf_rev.upgrade, rows_rev.upgrade
        )

    upgrade(1)
    check_upgrade(report, engine, capture, "upgrade 1", exp, wf_rows, wf_usage, wf_malformed, len(workflows))
    sizes = {
        t: scalar(engine, "SELECT pg_total_relation_size(CAST(:t AS regclass))", t=t)
        for t in ("assistant_mcp_servers", "skill_mcp_servers", "workflow_mcp_servers")
    }
    rows_1 = {a: fetch_rows(engine, t, fk) for a, t, fk in ASSETS}

    timings[f"downgrade: {ROWS_REVISION} then {WORKFLOW_REVISION} (one transaction)"] = run_in_one_transaction(
        engine, rows_rev.downgrade, wf_rev.downgrade
    )
    for asset, _, _ in ASSETS:
        with engine.connect() as conn:
            got = {r[0]: r[1] for r in conn.execute(text(f"SELECT id, mcp_servers FROM {asset}"))}  # noqa: S608 - fixed table names
        report.check(
            f"downgrade: {asset}.mcp_servers rebuilt from the rows (same order and fields)",
            got == exp[asset].kept_json,
            diff_dicts(got, exp[asset].kept_json),
        )
    with engine.connect() as conn:
        usage = {r[0]: r[1] for r in conn.execute(text("SELECT id, usage_count FROM mcp_configs"))}
    # The old rule: assistants only, enabled entries, custom copies included.
    want_usage = {c: len(exp["assistants"].used_by.get(c, ())) for c in cat.live}
    report.check(
        "downgrade: usage_count recomputed from the assistant rows", usage == want_usage, diff_dicts(usage, want_usage)
    )
    report.check(
        "downgrade: the row tables are gone",
        not (
            columns(engine, "assistant_mcp_servers")
            | columns(engine, "skill_mcp_servers")
            | columns(engine, "workflow_mcp_servers")
        ),
    )
    capture.messages.clear()

    # Second upgrade runs on the rebuilt JSON: nothing is dropped or cleared any more, and the entries are the same.
    exp_2 = {
        "assistants": expect_assets(exp["assistants"].kept_json, live),
        "skills": expect_assets(exp["skills"].kept_json, live),
    }
    upgrade(2)
    check_upgrade(report, engine, capture, "upgrade 2", exp_2, wf_rows, wf_usage, wf_malformed, len(workflows))
    for asset, table, fk in ASSETS:
        report.check(
            f"upgrade 2: {asset} is clean (nothing dropped, cleared or invalid)",
            (exp_2[asset].dropped, exp_2[asset].id_cleared, exp_2[asset].invalid) == (0, 0, 0)
            and exp_2[asset].entries == len(rows_1[asset]),
            f"{exp_2[asset].entries} entries vs {len(rows_1[asset])} rows after upgrade 1",
        )
        again = fetch_rows(engine, table, fk)
        by_asset = lambda rows: {  # noqa: E731
            a: [v for (x, _), v in sorted(rows.items(), key=lambda kv: kv[0][1]) if x == a] for a, _ in rows
        }
        report.check(
            f"upgrade 2: {asset} rows hold the same entries in the same order as after upgrade 1",
            by_asset(again) == by_asset(rows_1[asset]),
        )
    report.check(
        "assistant_configurations untouched by the whole round trip",
        snapshots_before == scalar(engine, SNAPSHOT_HASH_SQL),
    )
    n_assets = {"assistants": len(a_values), "skills": len(s_values)}
    render(report, args, timings, sizes, exp, n_assets, wf_rows, wf_usage, len(workflows), schema)
    return report


def main() -> int:
    args = parse_args()
    url = args.pg_url.replace("postgresql://", "postgresql+psycopg2://", 1)
    schema = f"mcp_rehearsal_{uuid.uuid4().hex[:10]}"
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
    capture = LogCapture()
    for name in ("alembic.mcp_server_rows", "alembic.workflow_mcp_servers"):
        logger = logging.getLogger(name)
        logger.addHandler(capture)
        logger.setLevel(logging.WARNING)
        logger.propagate = False
    try:
        report = rehearse(engine, args, schema, capture)
    finally:
        engine.dispose()
        if not args.keep_schema:
            with admin.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()
    text_report = "\n".join(report.lines)
    sys.stdout.write(text_report + "\n")
    if args.report:
        Path(args.report).write_text(text_report + "\n", encoding="utf-8")
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(main())
