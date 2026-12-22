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

"""Every message id the backend builds fits the runtime's 128-byte limit and is a UUID (one case per builder)."""

from __future__ import annotations
from codemie.service.codeminions.channel.delivery import DeliveryResult

import asyncio
from uuid import UUID, uuid4

import pytest

from codemie.service.codeminions.channel import outbox
from codemie.service.codeminions.channel.host_channel import OutboxHostChannel

MAX_MESSAGE_ID_BYTES = 128


def _admin_message_id() -> str:
    """The id ``OutboxHostChannel.send`` gives an admin message, captured from the real code path."""
    captured: list[str] = []

    class _Client:
        def check_message(self, message_id, kind, payload, *, version):
            captured.append(message_id)

    async def _deliver(session_id):
        return DeliveryResult()

    channel = OutboxHostChannel(_Client(), lambda *_: None)  # type: ignore[arg-type]
    channel._version_of = lambda sid: 1  # type: ignore[method-assign]
    channel._insert = lambda sid, message_id, kind, payload: None  # type: ignore[method-assign]
    channel.deliver = _deliver  # type: ignore[method-assign]
    asyncio.run(channel.send(uuid4(), "admin.note", {}))
    assert len(captured) == 1
    return captured[0]


BUILDERS = {
    "agent": lambda: outbox.agent_message_id(str(uuid4())),
    "control": lambda: outbox.control_message_id(str(uuid4())),
    "stop_step": lambda: outbox.stop_step_message_id(str(uuid4())),
    "checkpoint_retry": lambda: outbox.checkpoint_retry_message_id(outbox.control_message_id(str(uuid4()))),
    "approval": lambda: outbox.approval_message_id(str(uuid4())),
    "admin": _admin_message_id,
}


@pytest.mark.parametrize("name", list(BUILDERS))
def test_every_id_builder_fits_128_bytes(name):
    message_id = BUILDERS[name]()

    assert isinstance(message_id, str)
    assert len(message_id.encode("utf-8")) <= MAX_MESSAGE_ID_BYTES
    UUID(message_id)


def test_checkpoint_retry_id_differs_from_the_refused_id_and_fits_128_bytes():
    refused = outbox.control_message_id(str(uuid4()))
    ids = [refused]
    for _ in range(3):  # a retry of a retry: each derived from the id it replaces
        ids.append(outbox.checkpoint_retry_message_id(ids[-1]))

    assert len(set(ids)) == len(ids)
    assert outbox.checkpoint_retry_message_id(refused) == ids[1]  # derived, so a re-run writes the same id
    for message_id in ids:
        assert len(message_id.encode("utf-8")) <= MAX_MESSAGE_ID_BYTES
        UUID(message_id)


def test_stop_step_id_differs_from_the_stop_rows_checkpoint_id():
    stop_row_id = str(uuid4())

    assert outbox.stop_step_message_id(stop_row_id) != outbox.control_message_id(stop_row_id)
    assert outbox.stop_step_message_id(stop_row_id) == outbox.stop_step_message_id(stop_row_id)
