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

"""Per-item work of the reconcile pass's snapshot-row steps (spec "Reconciliation loop", items 6-9).

The ``Reconciler`` lists the items and isolates each one; this module holds what is done to one item:

- retention: an expired continue-source row (any reason) goes through the fenced ``delete_stop_tag`` with the
  state re-checked; a lost fence or a session that moved on skips it;
- pending: ``reread_pending`` for one session;
- delete failed: ``delete_tag`` again, whatever the session state;
- uncertain: the tag is read by name; ``NotFound`` sets the row ``failed``, a tag that exists is deleted, and a read
  error leaves the row as it is.

Logs carry ids, states and error type names only.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from codemie.configs.logger import logger
from codemie.rest_api.models.codeminions import SnapshotRowState
from codemie.service.codeminions.sessions.snapshots import reread_pending
from codemie.service.codeminions.sessions.stop_tags import delete_stop_tag
from codemie.service.codeminions.sandbox.errors import NotFound, ProviderUnavailable, SandboxError

if TYPE_CHECKING:
    from codemie.repository.codeminions_session_repository import CodeMinionsSessionRepository
    from codemie.rest_api.models.codeminions import CodeMinionsSessionSnapshot
    from codemie.service.codeminions.runtime import CodeMinionsRuntime
    from codemie.service.codeminions.sessions.snapshots import SnapshotEngine


def row_key(row: CodeMinionsSessionSnapshot) -> str:
    """How a row is named in the pass's logs."""
    return row.id


class SnapshotRowSteps:
    """What the snapshot-row steps do to one row (or, for pending, one session)."""

    def __init__(
        self, repository: CodeMinionsSessionRepository, runtime: CodeMinionsRuntime, engine: SnapshotEngine
    ) -> None:
        self._repo = repository
        self._runtime = runtime
        self._engine = engine

    async def retain(self, row: CodeMinionsSessionSnapshot) -> None:
        """Delete an expired stop row's tag through the continue fence; a lost fence, or a session no longer stopped
        (or failed with a stop reason) on the fresh read, leaves it."""
        state = await delete_stop_tag(self._repo, self._engine, row, retained_only=True)
        if state is None:
            logger.info(
                f"CodeMinions reconcile left stop row {row.id} of session {row.session_id}: fence lost or not retained"
            )
            return
        logger.info(f"CodeMinions reconcile retention set row {row.id} to {state}")

    async def reread(self, session_id: str) -> None:
        await reread_pending(self._repo, self._runtime.port, session_id)

    async def retry_delete(self, row: CodeMinionsSessionSnapshot) -> None:
        state = await self._engine.delete_tag(row.session_id, row)
        logger.info(f"CodeMinions reconcile delete retry set row {row.id} to {state}")

    async def resolve_uncertain(self, row: CodeMinionsSessionSnapshot) -> None:
        """``NotFound`` -> ``failed``; an existing tag is deleted; any other read error leaves the row."""
        try:
            await self._runtime.port.get_snapshot(row.tag_name)
        except NotFound:
            await asyncio.to_thread(self._repo.set_row_state, row.id, SnapshotRowState.FAILED)
            logger.info(f"CodeMinions reconcile set uncertain row {row.id} to {SnapshotRowState.FAILED}")
            return
        except ProviderUnavailable:
            raise
        except SandboxError as exc:
            logger.warning(f"CodeMinions reconcile left uncertain row {row.id}: {type(exc).__name__}")
            return
        state = await self._engine.delete_tag(row.session_id, row)
        logger.info(f"CodeMinions reconcile set uncertain row {row.id} to {state}")
