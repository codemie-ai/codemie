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

"""The SharePoint fetch time limit: what it writes, and that nothing but shutdown stops it."""

import asyncio
import threading
from unittest.mock import MagicMock, patch

import pytest

from codemie.service.index import sharepoint_fetch_sweep as sweep

FAST = 0.01


def _sp_index(auth_type, idx_id="sp-1"):
    idx = MagicMock()
    idx.id = idx_id
    idx.sharepoint.auth_type = auth_type
    return idx


def _expire(indexes, **try_expire):
    with (
        patch.object(sweep.IndexInfo, "get_expired_sharepoint_fetching", return_value=indexes) as query,
        patch.object(sweep.IndexInfo, "try_expire_fetch", **try_expire) as expire,
        patch.object(sweep.SHAREPOINT_CONFIG, "fetch_timeout_seconds", 1800),
        patch.object(sweep, "logger") as logger,
    ):
        sweep.expire_sharepoint_fetches()
    return query, expire, logger


@pytest.mark.parametrize(
    "auth_type, expected, unexpected",
    [
        ("integration", "Check the SharePoint integration details", "Microsoft"),
        ("oauth_codemie", "Sign in with Microsoft again on the edit page", "client secret"),
        ("oauth_custom", "Sign in with Microsoft again on the edit page", "client secret"),
    ],
)
def test_an_expired_fetch_moves_to_error_with_the_remedy_for_its_sign_in(auth_type, expected, unexpected):
    _, expire, _ = _expire([_sp_index(auth_type)], return_value=True)

    expire.assert_called_once()
    index_id, limit_seconds, message = expire.call_args.args
    assert (index_id, limit_seconds) == ("sp-1", 1800)
    assert "did not finish within 30 minutes" in message
    assert expected in message and unexpected not in message
    assert "Save & Reindex" in message
    assert "very large" in message and "fetch time limit" in message


def test_the_query_uses_the_limit_and_the_batch_size():
    query, _, _ = _expire([])

    query.assert_called_once_with(1800, limit=sweep.STORAGE_CONFIG.stale_indexing_resume_batch_size)


def test_one_failing_row_does_not_stop_the_rest():
    _, expire, logger = _expire(
        [_sp_index("integration", "sp-1"), _sp_index("integration", "sp-2")], side_effect=[Exception("boom"), True]
    )

    assert [c.args[0] for c in expire.call_args_list] == ["sp-1", "sp-2"]
    assert "sp-1" in logger.error.call_args.args[0]


def test_a_row_another_pod_already_expired_is_not_reported():
    _, _, logger = _expire([_sp_index("integration")], return_value=False)

    logger.info.assert_not_called()


async def _run_until(condition: threading.Event, pass_fn):
    """Run the loop with `pass_fn` as its pass until `condition` is set; return the cancelled task."""
    with patch.object(sweep, "expire_sharepoint_fetches", pass_fn), patch.object(sweep, "logger") as logger:
        task = asyncio.create_task(sweep.run_sharepoint_fetch_sweep(FAST))
        try:
            assert await asyncio.to_thread(condition.wait, 5), "the sweep never got there"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    return task, logger


@pytest.mark.asyncio
async def test_the_loop_keeps_running_after_a_failed_pass():
    calls = []
    second_pass = threading.Event()

    def pass_fn():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database is down")
        second_pass.set()

    _, logger = await _run_until(second_pass, pass_fn)

    assert "SharePoint fetch sweep failed" in logger.error.call_args.args[0]


@pytest.mark.asyncio
async def test_the_loop_stops_on_shutdown():
    ran = threading.Event()

    task, _ = await _run_until(ran, ran.set)

    assert task.cancelled()


@pytest.mark.asyncio
async def test_a_pass_never_runs_on_the_event_loop_thread():
    threads = []
    ran = threading.Event()

    def pass_fn():
        threads.append(threading.current_thread())
        ran.set()

    await _run_until(ran, pass_fn)

    assert threads[0] is not threading.main_thread()


@pytest.mark.asyncio
async def test_the_loop_runs_while_the_shared_thread_pool_is_full():
    """Indexing and requests share the loop's default pool; the limit that supervises them must not wait there."""
    from concurrent.futures import ThreadPoolExecutor

    release, ran = threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    blocker = loop.run_in_executor(None, release.wait, 10)

    with patch.object(sweep, "expire_sharepoint_fetches", ran.set):
        task = asyncio.create_task(sweep.run_sharepoint_fetch_sweep(FAST))
        try:
            for _ in range(300):
                if ran.is_set():
                    break
                await asyncio.sleep(0.01)
            assert ran.is_set()
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, blocker, return_exceptions=True)
