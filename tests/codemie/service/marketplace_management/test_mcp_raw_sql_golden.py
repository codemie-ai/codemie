# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Golden-result tests for the raw SQL that read assistant MCP servers (EPMCDME-16490, AC 9).

The OLD query text (from git, before the MCP servers moved to `assistant_mcp_servers`) runs against a
LEGACY-shaped `assistants` table (with the `mcp_servers` JSONB column) in its own schema; the NEW code
runs against the row tables seeded with the same entries. Both must give the same results, and the
results are frozen below as literals.

Seed covers a link, a disabled entry, a custom copy, a duplicate, an explicit `id` / `server_name` key
(extra legacy keys kept in `options`), an assistant without servers and a private draft.
Not covered on purpose: an entry without a string `name` (the migration skips it, see the task report).
"""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlmodel import Session

from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.models.mcp_server_rows import DEDICATED_KEYS, AssistantMcpServer
from codemie.service.leaderboard.collector import _has_mcp_servers_sql
from codemie.service.marketplace_management import audit_read_repository as repo
from tests.codemie.rest_api.models.mcp_rows_pg_support import (  # noqa: F401  (pg_engine is a fixture)
    LIVE,
    LIVE_2,
    _engine_url,
    entry,
    pg_engine,
    requires_pg,
)

pytestmark = requires_pg

# id -> (is_global, marketplace_status, unique_users_count, creator, entries)
SEED = {
    "a1": (
        True,
        "APPROVED",
        5,
        "alice",
        [
            entry("srv-a", LIVE),
            entry("srv-b", LIVE_2, enabled=False),
            entry("srv-a", LIVE, custom=True, config={"command": "uvx"}),
            entry("srv-a", LIVE),
        ],
    ),
    "a2": (True, "APPROVED", 2, "alice", [entry("n", None, id="explicit-id", command="npx")]),
    "a3": (False, "PENDING_REVIEW", 1, "bob", [entry("x", None, server_name="sn"), entry("srv-b", LIVE_2)]),
    "a4": (False, "DRAFT", 9, "bob", [entry("secret", LIVE)]),
    "a5": (True, "APPROVED", 4, "bob", []),
    "a6": (True, "APPROVED", 3, "carol", [entry("only-off", LIVE, enabled=False)]),
    "a7": (True, "APPROVED", 1, "carol", [entry("u", None, url="http://u", server_name="s")]),
}

# Frozen results of the old queries on SEED (facet counts entries, so the duplicate and custom copy count).
GOLDEN_FACET = [
    {"value": "srv-a", "count": 3, "total_users": 15},
    {"value": "srv-b", "count": 2, "total_users": 6},
    {"value": "explicit-id", "count": 1, "total_users": 2},
    {"value": "only-off", "count": 1, "total_users": 3},
    {"value": "u", "count": 1, "total_users": 1},
    {"value": "x", "count": 1, "total_users": 1},
]
GOLDEN_FILTER = {
    "srv-a": ["a1"],
    "srv-b": ["a1", "a3"],
    "explicit-id": ["a2"],
    "only-off": ["a6"],
    "n": [],
    "sn": [],
    "nope": [],
}
# Any entry counts, enabled or not, in or out of the marketplace scope (a4 is a private draft).
GOLDEN_WITH_MCPS = {"alice": 2, "bob": 2, "carol": 2}

# OLD query text, verbatim from git (audit_read_repository.py / collector.py before EPMCDME-16490).
OLD_MCP_ID = "COALESCE(e->>'id', e->>'name', e->>'server_name', e->>'url')"
OLD_FILTER = (
    "EXISTS (SELECT 1 FROM jsonb_array_elements(COALESCE(a.mcp_servers, '[]'::jsonb)) e "
    f"         WHERE {OLD_MCP_ID} = :mcp)"
)
OLD_FACET_EXPAND = (
    f"SELECT {OLD_MCP_ID} AS value, COALESCE(a.unique_users_count, 0) AS users "
    "  FROM assistants a, jsonb_array_elements(COALESCE(a.mcp_servers, '[]'::jsonb)) e "
    f" WHERE {repo._CATALOGUE_SCOPE}"
)
OLD_WITH_MCPS = "COALESCE(jsonb_array_length(a.mcp_servers), 0) > 0"


@pytest.fixture
def legacy_engine():
    """A schema holding a legacy-shaped `assistants` table (JSONB `mcp_servers`) seeded with SEED."""
    schema = f"mcpleg16490_{uuid.uuid4().hex[:12]}"
    admin = create_engine(_engine_url())
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(_engine_url(), connect_args={"options": f"-csearch_path={schema},public"})
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE assistants (id varchar PRIMARY KEY, is_global boolean, marketplace_status varchar, "
                    "unique_users_count integer, creator varchar, mcp_servers jsonb)"
                )
            )
            for aid, (is_global, status, users, creator, entries) in SEED.items():
                conn.execute(
                    text("INSERT INTO assistants VALUES (:i, :g, :s, :u, :c, CAST(:m AS jsonb))"),
                    {"i": aid, "g": is_global, "s": status, "u": users, "c": creator, "m": json.dumps(entries)},
                )
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


@pytest.fixture
def new_engine(pg_engine):  # noqa: F811
    """The same SEED as rows in the new schema."""
    with Session(pg_engine) as session:
        for aid, (is_global, status, users, creator, _entries) in SEED.items():
            session.add(
                Assistant(
                    id=aid,
                    name=aid,
                    description="d",
                    system_prompt="p",
                    is_global=is_global,
                    marketplace_status=status,
                    unique_users_count=users,
                    creator=creator,
                )
            )
        session.flush()
        for aid, (*_, entries) in SEED.items():
            for position, item in enumerate(entries):
                # Built like the migration does (entry minus dedicated keys -> options), so legacy keys
                # that `MCPServerDetails` would drop (`id`, `server_name`, `url`) are kept.
                row = AssistantMcpServer(
                    assistant_id=aid,
                    position=position,
                    name=item['name'],
                    enabled=item['enabled'],
                    use_custom_config=item['use_custom_config'],
                    mcp_config_id=item['mcp_config_id'],
                    config=item.get('config'),
                    options={k: v for k, v in item.items() if k not in DEDICATED_KEYS},
                )
                session.add(row)
        session.commit()
    return pg_engine


def _facet_old(engine) -> list[dict]:
    sql = (
        f"WITH expanded AS ({OLD_FACET_EXPAND}) SELECT value, count(*) AS n, sum(users) AS total_users "
        "FROM expanded WHERE value IS NOT NULL GROUP BY value ORDER BY n DESC, value"
    )
    with engine.connect() as conn:
        return [
            {"value": r["value"], "count": int(r["n"]), "total_users": int(r["total_users"] or 0)}
            for r in conn.execute(text(sql)).mappings()
        ]


def _facet_new(engine) -> list[dict]:
    with Session(engine) as session:
        return [dict(r) for r in repo.catalogue_facet(session, "mcps")]


def _new_filter_clause() -> str:
    kwargs = {
        "bucket": None,
        "reason": None,
        "tier": None,
        "verdict": None,
        "category": None,
        "cluster_id": None,
        "q": None,
        "rule": None,
    }
    base, _ = repo._cleanup_filters(mcp=None, **kwargs)
    with_mcp, _ = repo._cleanup_filters(mcp="x", **kwargs)
    return with_mcp.removeprefix(base + " AND ")


def _ids(engine, clause: str, value: str) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(text(f"SELECT a.id FROM assistants a WHERE {clause} ORDER BY a.id"), {"mcp": value})
        return [r[0] for r in rows]


def _with_mcps(engine, predicate: str) -> dict[str, int]:
    sql = f"SELECT a.creator, COUNT(*) FILTER (WHERE {predicate})::int AS n FROM assistants a GROUP BY a.creator"
    with engine.connect() as conn:
        return {creator: n for creator, n in conn.execute(text(sql)) if n}


def _schema(engine) -> str:
    with engine.connect() as conn:
        return conn.execute(text("SELECT current_schema()")).scalar_one()


def test_old_queries_produce_the_golden_values(legacy_engine) -> None:
    assert _facet_old(legacy_engine) == GOLDEN_FACET
    for value, expected in GOLDEN_FILTER.items():
        assert _ids(legacy_engine, OLD_FILTER, value) == expected, value
    assert _with_mcps(legacy_engine, OLD_WITH_MCPS) == GOLDEN_WITH_MCPS


def test_catalogue_facet_over_rows_equals_the_old_json_facet(legacy_engine, new_engine) -> None:
    assert _facet_new(new_engine) == _facet_old(legacy_engine) == GOLDEN_FACET


def test_mcp_filter_over_rows_equals_the_old_json_filter(legacy_engine, new_engine) -> None:
    clause = _new_filter_clause()
    for value, expected in GOLDEN_FILTER.items():
        assert _ids(new_engine, clause, value) == _ids(legacy_engine, OLD_FILTER, value) == expected, value


def test_assistants_with_mcps_over_rows_equals_the_old_json_count(legacy_engine, new_engine) -> None:
    predicate = _has_mcp_servers_sql(_schema(new_engine))
    assert _with_mcps(new_engine, predicate) == _with_mcps(legacy_engine, OLD_WITH_MCPS) == GOLDEN_WITH_MCPS
