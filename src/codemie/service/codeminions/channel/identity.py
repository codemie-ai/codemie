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

"""Call identity: where, as whom and at which contract version a ``ChannelClient`` call reaches a session's host.

One builder, ``call_identity``, read by the owner's ``hello`` (``_Context``), the poll task (``_Channel``) and the
outbox channel (``_Target``), so the three never disagree on the address, token, wire session id, stream or version.
The token is opened through ``tokens.open_token`` and never shown in a repr.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from codemie.rest_api.models.codeminions import CodeMinionsBinding
from codemie.service.codeminions.channel import tokens
from codemie.service.codeminions.channel.answers import speaking_version
from codemie.service.codeminions.sandbox.values import ChannelAddress

AddressOf = Callable[[CodeMinionsBinding], ChannelAddress]
VersionOf = Callable[[CodeMinionsBinding | None], int]


@dataclass(frozen=True)
class CallIdentity:
    """The common arguments of every ``ChannelClient`` call for one binding and channel position."""

    address: ChannelAddress
    token: str = field(repr=False)
    wire_session_id: str
    stream: str | None  # the position's stream; None before the first hello opened one
    contract_version: int
    # The owner lease epoch ``hello`` and ``send`` carry (``sending_epoch_in``); None where the call sends neither.
    lease_epoch: int | None = None


def call_identity(
    binding: CodeMinionsBinding,
    position: Any,
    address_of: AddressOf,
    *,
    version_of: VersionOf = speaking_version,
    lease_epoch: int | None = None,
) -> CallIdentity:
    """The call identity of ``binding`` (which must hold a token) at ``position`` (None: no position yet).

    The version is ``version_of(binding)``, ``speaking_version`` by default: it raises ``ContractNotServed`` when
    the binding's stored version is not served by this build.
    """
    return CallIdentity(
        address=address_of(binding),
        token=tokens.open_token(binding.token_enc),
        wire_session_id=binding.bound_session_id or binding.session_id,
        stream=None if position is None else position.stream,
        contract_version=version_of(binding),
        lease_epoch=lease_epoch,
    )
