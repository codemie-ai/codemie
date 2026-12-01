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

"""Two overlapping saves of one asset's MCP list must not keep both lists (EPMCDME-15629 review).

Both sessions load the stored rows, then each replaces the list. Without the parent lock and the sweep of
rows the second session never loaded, the second save's DELETE-by-primary-key matches nothing (the first save
already replaced those rows) and both new sets are committed.
"""

from __future__ import annotations

import threading
import time

import pytest
from sqlmodel import Session, select

from codemie.rest_api.models.assistant import Assistant, MCPServerDetails
from codemie.rest_api.models.skill import Skill
from tests.codemie.rest_api.models import mcp_rows_pg_support as pg
from tests.codemie.rest_api.models.mcp_rows_pg_support import pg_engine  # noqa: F401

pytestmark = pg.requires_pg


def _servers(*names: str) -> list[MCPServerDetails]:
    return [MCPServerDetails(**pg.entry(name, pg.LIVE)) for name in names]


def _names(rows: list[tuple]) -> list[str]:
    return [r[0] for r in rows]


def _load(engine, model_cls, id_):
    session = Session(engine)
    obj = session.exec(select(model_cls).where(model_cls.id == id_)).one()
    _ = obj.mcp_servers  # rows are loaded now, before the other session commits
    return session, obj


@pytest.mark.parametrize(
    ("model_cls", "make", "rows", "table"),
    [
        (
            Assistant,
            lambda: Assistant(name="a", description="d", system_prompt="p"),
            pg.assistant_rows,
            "assistant_mcp_servers",
        ),
        (Skill, lambda: Skill(name="s", description="d", content="c"), pg.skill_rows, "skill_mcp_servers"),
    ],
    ids=["assistant", "skill"],
)
def test_second_save_with_stale_rows_replaces_the_first_list_not_adds_to_it(pg_engine, model_cls, make, rows, table):  # noqa: F811
    asset = make()
    asset.mcp_servers = _servers("old1", "old2")
    asset.save()

    session_a, a = _load(pg_engine, model_cls, asset.id)
    session_b, b = _load(pg_engine, model_cls, asset.id)  # loaded the same stored rows as `a`
    try:
        a.mcp_servers = _servers("from-a-1", "from-a-2")
        session_a.add(a)
        session_a.commit()

        b.mcp_servers = _servers("from-b")  # replaces rows that `a` already replaced
        session_b.add(b)
        session_b.commit()
    finally:
        session_a.close()
        session_b.close()

    assert _names(rows(pg_engine, asset.id)) == ["from-b"]
    assert pg.count_rows(pg_engine, table) == 1


def test_clearing_the_list_after_a_concurrent_save_leaves_no_rows(pg_engine):  # noqa: F811
    asset = Assistant(name="a", description="d", system_prompt="p")
    asset.mcp_servers = _servers("old")
    asset.save()

    session_a, a = _load(pg_engine, Assistant, asset.id)
    session_b, b = _load(pg_engine, Assistant, asset.id)
    try:
        a.mcp_servers = _servers("from-a")
        session_a.add(a)
        session_a.commit()

        b.mcp_servers = []
        session_b.add(b)
        session_b.commit()
    finally:
        session_a.close()
        session_b.close()

    assert pg.assistant_rows(pg_engine, asset.id) == []


def test_overlapping_flushes_wait_for_each_other_and_the_last_commit_wins(pg_engine):  # noqa: F811
    asset = Assistant(name="a", description="d", system_prompt="p")
    asset.mcp_servers = _servers("old")
    asset.save()

    session_a, a = _load(pg_engine, Assistant, asset.id)
    session_b, b = _load(pg_engine, Assistant, asset.id)
    a.mcp_servers = _servers("from-a-1", "from-a-2")
    session_a.add(a)
    session_a.flush()  # holds the parent lock until it commits

    b_done = threading.Event()
    errors: list[BaseException] = []

    def save_b() -> None:
        try:
            b.mcp_servers = _servers("from-b")
            session_b.add(b)
            session_b.commit()
        except BaseException as exc:  # noqa: BLE001 - reported to the main thread
            errors.append(exc)
        finally:
            b_done.set()

    thread = threading.Thread(target=save_b)
    thread.start()
    try:
        time.sleep(1.0)
        assert not b_done.is_set(), "the second save must wait for the first one's lock"
        session_a.commit()
        thread.join(timeout=20)
    finally:
        session_a.close()
        thread.join(timeout=20)
        session_b.close()

    assert not errors, errors
    assert _names(pg.assistant_rows(pg_engine, asset.id)) == ["from-b"]


def test_a_single_save_is_unchanged(pg_engine):  # noqa: F811
    asset = Assistant(name="a", description="d", system_prompt="p")
    asset.mcp_servers = _servers("x", "y")
    asset.save()

    session, loaded = _load(pg_engine, Assistant, asset.id)
    try:
        loaded.mcp_servers = [MCPServerDetails(**pg.entry("z", pg.LIVE_2))]
        session.add(loaded)
        session.commit()
    finally:
        session.close()

    assert _names(pg.assistant_rows(pg_engine, asset.id)) == ["z"]
