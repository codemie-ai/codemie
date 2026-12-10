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

"""The re-price sweep moves `session_dims.updated_at` of a session whose stored cost it rewrote (EPMCDME-17196, B4):
Control Plane re-reads the stored days of a session by `max(updated_at)`. The queue mark does not (it only queues), and
a session whose unit failed and rolled back does not."""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest

from codemie.repository.cli_analytics.postgres import meta_reprice, price_meta_switch
from codemie.repository.cli_analytics.postgres.price_meta_switch import MetaCandidate, MetaStamp


class RecordingConnection:
    """Records `execute` calls; answers `fetch` with the queued rows, in order."""

    def __init__(self, fetches: list[list[dict]] | None = None, status: str = "UPDATE 1") -> None:
        self.executed: list[tuple] = []
        self._fetches = list(fetches or [])
        self._status = status

    async def execute(self, sql: str, *args, **kwargs) -> str:
        self.executed.append((sql, args))
        return self._status

    async def fetch(self, sql: str, *args, **kwargs) -> list[dict]:
        return self._fetches.pop(0) if self._fetches else []

    def transaction(self):
        @asynccontextmanager
        async def _tx():
            yield

        return _tx()


def _stamp(session_id: str = "s1") -> MetaStamp:
    return MetaStamp(session_id, "k", "k", None)


def test_the_cas_stamp_moves_updated_at_with_the_key() -> None:
    assert "updated_at = CASE WHEN d.priced_meta_key IS DISTINCT FROM s.target THEN now()" in (
        price_meta_switch._STAMP_PRICED_META
    )


def test_the_failed_key_write_moves_updated_at_only_when_asked() -> None:
    sql = price_meta_switch._FAIL_PRICED_META
    assert "updated_at = CASE WHEN $5::boolean THEN now() ELSE d.updated_at END" in sql


def test_the_queue_mark_does_not_touch_updated_at() -> None:
    assert "updated_at" not in price_meta_switch._MARK_REPRICE
    assert "updated_at" not in price_meta_switch._NEXT_PARTIAL_SESSIONS


@pytest.mark.asyncio
@pytest.mark.parametrize("repriced", [False, True])
async def test_fail_priced_meta_binds_whether_the_costs_were_rewritten(repriced: bool) -> None:
    conn = RecordingConnection()

    assert await price_meta_switch.fail_priced_meta(conn, [_stamp()], True, repriced=repriced) == 1  # type: ignore[arg-type]

    (sql, args) = conn.executed[0]
    assert sql == price_meta_switch._FAIL_PRICED_META
    assert args[3:] == (True, repriced)


@pytest.mark.asyncio
async def test_fail_priced_meta_defaults_to_leaving_updated_at_alone() -> None:
    conn = RecordingConnection()

    await price_meta_switch.fail_priced_meta(conn, [_stamp()], True)  # type: ignore[arg-type]

    assert conn.executed[0][1][4] is False


@pytest.mark.asyncio
async def test_mark_partial_reprice_writes_only_the_queue_columns() -> None:
    conn = RecordingConnection(fetches=[[{"session_id": "s1"}]])

    with (
        patch.object(price_meta_switch, "_wal_start", AsyncMock(return_value=None)),
        patch.object(price_meta_switch, "_wal_since", AsyncMock(return_value=None)),
    ):
        result = await price_meta_switch.mark_partial_reprice(conn, batch=10)  # type: ignore[arg-type]

    assert result.marked == 1
    assert [sql for sql, _ in conn.executed] == [price_meta_switch._MARK_REPRICE]


async def _reprice_batch(conn: RecordingConnection, bounded_ids: list[str], batch: list[MetaCandidate]):
    """`_reprice_batch` with its SQL helpers replaced; returns the `fail_priced_meta` mock."""
    fail = AsyncMock(return_value=len(bounded_ids))
    with (
        patch.object(meta_reprice, "session_model_names", AsyncMock(return_value=[])),
        patch.object(meta_reprice, "read_classifier_names", AsyncMock(return_value={})),
        patch.object(meta_reprice, "update_session_sort_keys", AsyncMock(return_value=0)),
        patch.object(meta_reprice, "fail_priced_meta", fail),
        patch.object(meta_reprice, "stamp_priced_meta", AsyncMock(return_value=len(batch) - len(bounded_ids))),
    ):
        await meta_reprice._reprice_batch(conn, lambda names: {}, batch, True, "v1")  # type: ignore[arg-type]
    return fail


@pytest.mark.asyncio
async def test_a_session_the_bound_rejected_is_failed_with_its_costs_rewritten() -> None:
    conn = RecordingConnection(fetches=[[], [{"session_id": "s1", "bounded_rows": 2}]])
    batch = [MetaCandidate("s1", "k", None, True), MetaCandidate("s2", "k", None, True)]

    fail = await _reprice_batch(conn, ["s1"], batch)

    fail.assert_awaited_once()
    assert [s.session_id for s in fail.await_args.args[1]] == ["s1"]
    assert fail.await_args.kwargs == {"repriced": True}


@pytest.mark.asyncio
async def test_a_failed_unit_that_rolled_back_does_not_move_updated_at() -> None:
    conn = RecordingConnection()
    sweep = meta_reprice.MetaRepriceSweep()
    done = meta_reprice.MetaRepriceResult()
    fail = AsyncMock(return_value=1)

    with (
        patch.object(meta_reprice, "_reprice_batch", AsyncMock(side_effect=asyncpg.PostgresError("boom"))),
        patch.object(meta_reprice, "fail_priced_meta", fail),
    ):
        await sweep._reprice_isolating(  # type: ignore[arg-type]
            conn, lambda names: {}, [MetaCandidate("s1", "k", None, True)], True, "v1", float("inf"), done
        )

    fail.assert_awaited_once()
    assert "repriced" not in fail.await_args.kwargs
    assert done.failed == {"error": 1}
    assert done.touched == []
