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

"""The port through which the backend talks to the host process inside a session's sandbox (spec "Outbox").

Every message to the host is an outbox row, delivered by any pod when ``outbox.deliverable`` holds; only the owner
reacts to the host's answers. A snapshot's own control row (``session.checkpoint``, ``session.stop``) and the
``session.agent`` row are written by the guarded session update itself, with their snapshot id or binding-derived id;
the caller then calls ``deliver``. The port never infers a row's snapshot, or whether to write a row, from the kind.

- ``send`` writes a row with no snapshot (``session.start``, admin messages), then delivers.
- ``enqueue_in`` writes such a row inside the caller's transaction and does not commit or deliver: the user messages
  write it together with their ``user.*`` event, then call ``deliver`` after the commit.
- ``hello`` records on the binding that a ``hello`` is due; the owner sends it.
- ``deliver`` sends the oldest deliverable ``pending`` row of the session; a row it could not send stays ``pending``.
- ``check`` runs ``send``'s pre-write checks alone (``InvalidRequest``/``MessageTooLarge``), with no row and no I/O, so
  a caller can refuse a message before acting on the session (the admin messages check before resuming).
- ``send_unrecorded`` is a best-effort direct send that writes no row: only the ``session.stop`` of a stop during
  setup (no marker, the sandbox is deleted next).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol
from uuid import UUID

if TYPE_CHECKING:
    from sqlmodel import Session


class HostChannel(Protocol):
    def check(self, kind: str, payload: dict[str, Any], /) -> None: ...

    async def send(self, session_id: UUID, kind: str, payload: dict[str, Any], /) -> None: ...

    def enqueue_in(self, db: Session, session_id: UUID | str, kind: str, payload: dict[str, Any], /) -> str: ...

    async def hello(self, session_id: UUID, /) -> None: ...

    async def deliver(self, session_id: UUID, /) -> None: ...

    async def send_unrecorded(self, session_id: UUID, kind: str, payload: dict[str, Any], /) -> None: ...
