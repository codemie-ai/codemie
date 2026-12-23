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

"""The time limit on a SharePoint fetch: one that runs past it moves to Error.

Started with the app rather than by the trigger engine, which is off by default. Every pod runs it: the
UPDATE behind `try_expire_fetch` is conditional, so only one of them moves a given row.
"""

import asyncio

from codemie.configs import logger
from codemie.core.thread_context import ContextExecutor
from codemie.datasource.datasources_config import SHAREPOINT_CONFIG, STORAGE_CONFIG
from codemie.rest_api.models.index import IndexInfo

SWEEP_INTERVAL_SECONDS = 60


def _build_fetch_expired_message(index_info: IndexInfo, limit_seconds: int) -> str:
    limit_minutes = limit_seconds // 60
    auth_type = getattr(getattr(index_info, "sharepoint", None), "auth_type", "integration")
    if auth_type in ("oauth_codemie", "oauth_custom"):
        remedy = "Sign in with Microsoft again on the edit page"
    else:
        remedy = "Check the SharePoint integration details (client ID, client secret, tenant ID) and the site URL"
    return (
        f'The fetch did not finish within {limit_minutes} minutes. {remedy}, then use "Save & Reindex". '
        "If the site is very large, ask an administrator to raise the fetch time limit."
    )


def expire_sharepoint_fetches() -> None:
    """Move SharePoint fetches older than fetch_timeout_seconds to Error."""
    limit_seconds = SHAREPOINT_CONFIG.fetch_timeout_seconds
    expired = IndexInfo.get_expired_sharepoint_fetching(
        limit_seconds, limit=STORAGE_CONFIG.stale_indexing_resume_batch_size
    )
    for index_info in expired:
        try:
            message = _build_fetch_expired_message(index_info, limit_seconds)
            if IndexInfo.try_expire_fetch(index_info.id, limit_seconds, message):
                logger.info(f"SharePoint fetch sweep: index_id={index_info.id} moved to Error")
        except Exception as e:
            logger.error(f"SharePoint fetch sweep: failed to expire fetch index_id={index_info.id}: {e}", exc_info=True)


async def run_sharepoint_fetch_sweep(interval_seconds: float = SWEEP_INTERVAL_SECONDS) -> None:
    """Run the sweep every `interval_seconds` until cancelled; a failed pass is logged and retried."""
    loop = asyncio.get_running_loop()
    # A worker of its own: the indexing jobs this supervises can fill the shared pools.
    executor = ContextExecutor(max_workers=1, thread_name_prefix="sharepoint-fetch-sweep", keep_time=True)
    try:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await loop.run_in_executor(executor, expire_sharepoint_fetches)
            except Exception as e:
                logger.error(f"SharePoint fetch sweep failed: {e}", exc_info=True)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
