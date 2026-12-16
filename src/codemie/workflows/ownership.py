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

"""The recovery generation an executor runs under, and the guarded writes made with it.

One ``Ownership`` is shared by the executor, its execution service, its checkpoint saver and its nodes.
Once a write is refused the run is stopped: later row and checkpoint writes are skipped, and a later step row is
refused with ``OwnershipLostError``, so no new node work starts.
"""

import threading

from codemie.core.exceptions import OwnershipLostError


class Ownership:
    def __init__(self, held: int | None = None, root_execution_id: str | None = None, *, managed: bool = True):
        self.held = held
        self.root_execution_id = root_execution_id
        self.managed = managed
        self._stopped = threading.Event()

    @classmethod
    def none(cls) -> "Ownership":
        """No generation held: every write is the plain, unguarded one."""
        return cls(managed=False)

    def acquire(self, held: int | None, root_execution_id: str | None) -> None:
        """Record the generation read from the row at the start or resume of the run."""
        self.held = held
        self.root_execution_id = root_execution_id
        self.managed = True

    @property
    def stopped(self) -> bool:
        return self._stopped.is_set()

    def mark_stopped(self) -> None:
        self._stopped.set()

    def ensure_active(self) -> None:
        """Raise ``OwnershipLostError`` once the run is stopped: another owner runs this execution."""
        if self.stopped:
            raise OwnershipLostError(self.root_execution_id, self.held)

    def write_row(self, execution, **update_kwargs):
        """Update the execution row; refused when another owner holds a newer generation."""
        if self.stopped:
            return None
        if not self.managed:
            return execution.update(**update_kwargs)
        try:
            return execution.update_guarded(
                expected_generation=self.held, root_execution_id=self.root_execution_id, **update_kwargs
            )
        except OwnershipLostError:
            self.mark_stopped()
            raise

    def write_checkpoints(self, execution) -> None:
        if self.stopped:
            return
        if not self.managed:
            execution.write_checkpoints()
            return
        try:
            execution.write_checkpoints_guarded(expected_generation=self.held, root_execution_id=self.root_execution_id)
        except OwnershipLostError:
            self.mark_stopped()
            raise

    def save_state(self, state, **save_kwargs):
        """Save a step row; the root row is share-locked and compared in the same transaction."""
        self.ensure_active()
        if not self.managed:
            return state.save(**save_kwargs)
        try:
            return state.save_guarded(
                root_execution_id=self.root_execution_id, expected_generation=self.held, **save_kwargs
            )
        except OwnershipLostError:
            self.mark_stopped()
            raise

    def check_step(self, session) -> None:
        """Refuse, inside the caller's transaction, when the root row holds another generation."""
        if not self.managed or self.root_execution_id is None:
            return
        from codemie.core.workflow_models import WorkflowExecution

        try:
            WorkflowExecution.lock_generation_for_step(session, self.root_execution_id, self.held)
        except OwnershipLostError:
            self.mark_stopped()
            raise


def find_refusal(exc: BaseException | None) -> OwnershipLostError | None:
    """The ``OwnershipLostError`` behind ``exc``, found through ``__cause__``, ``__context__`` and ``original_exc``."""
    seen: set[int] = set()
    pending = [exc]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, OwnershipLostError):
            return current
        pending.extend((current.__cause__, current.__context__, getattr(current, "original_exc", None)))
    return None
