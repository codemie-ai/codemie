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

"""Typed failures of the E2 channel client. Messages carry ids and codes, never secrets."""

from __future__ import annotations

from typing import Any


class ChannelError(Exception):
    """Base of every channel failure; `retryable` tells the caller whether trying again can help."""

    retryable = False


class Fenced(ChannelError):
    """The router fenced this writer; a newer one owns the stream."""


class SeqGap(ChannelError):
    def __init__(self, oldest_seq: int, latest_seq: int):
        super().__init__(f"requested seq is below the retained window {oldest_seq}..{latest_seq}")
        self.oldest_seq = oldest_seq
        self.latest_seq = latest_seq


class SeqAhead(ChannelError):
    def __init__(self, latest_seq: int, stream: str, epoch: int | None = None):
        super().__init__(f"requested seq is ahead of latest {latest_seq} on stream {stream}")
        self.latest_seq = latest_seq
        self.stream = stream
        self.epoch = epoch


class StreamMismatch(ChannelError):
    def __init__(self, stream: str, latest_seq: int):
        super().__init__(f"stream is now {stream} at latest {latest_seq}")
        self.stream = stream
        self.latest_seq = latest_seq


class StaleLease(ChannelError):
    """409 ``stale_lease``: the host has accepted a higher owner lease epoch than the one this request carried.

    ``lease_epoch`` is the highest epoch the host has accepted; ``sent_epoch`` the one the refused request carried (set
    by the client). Not a Host-moved trigger and not retried: only the backend's lease row tells a lost lease (a quiet
    back-off) from an impossible one (a session failure with an alarm), see ``hello.HelloRunner.on_stale_lease``."""

    def __init__(self, lease_epoch: int, sent_epoch: int | None = None):
        super().__init__(f"host accepted lease epoch {lease_epoch}, the request carried {sent_epoch}")
        self.lease_epoch = lease_epoch
        self.sent_epoch = sent_epoch


class StateNotSaved(ChannelError):
    """500 ``state_not_saved``: the host could not save its session binding or lease threshold; nothing changed on
    it, so the same request (same ``message_id``) may be sent again."""

    retryable = True


class MessageTooLarge(ChannelError):
    """The message exceeds the contract's message_max_bytes."""


class ChannelUnauthorized(ChannelError):
    """The router rejected the credentials."""


class ContractUnsupported(ChannelError):
    def __init__(self, versions: list[int]):
        super().__init__(f"host supports contract versions {versions}")
        self.versions = versions


class ContractNotServed(ChannelError):
    """A binding's contract version that this build does not serve: ``newer`` when it is above ``current()``, else
    retired (below the oldest version the contract index lists)."""

    def __init__(self, version: int, newer: bool):
        state = "newer than this build" if newer else "retired"
        super().__init__(f"contract version {version} is not served: {state}")
        self.version = version
        self.newer = newer


class InvalidRequest(ChannelError):
    def __init__(self, detail: str):
        super().__init__(f"invalid request: {detail}")
        self.detail = detail


class HostRefused(ChannelError):
    """The router answered a 4xx the contract does not type (403, 404, 422, ...): the message is refused for good."""

    def __init__(self, status: int):
        super().__init__(f"host refused the request with status {status}")
        self.status = status


class FilePutRefused(HostRefused):
    """The sandbox refused a file put (``put_failed``, 409): a refusal for that file only. ``file_id`` is None when the
    answer names none; the refusal is then of the put the answer came to. The row stays pending and is sent again
    under the same file id (a restage)."""

    def __init__(self, file_id: str | None):
        super().__init__(409)
        self.file_id = file_id


class HostUnavailable(ChannelError):
    """The host did not answer; transient."""

    retryable = True


class ChannelProtocolError(ChannelError):
    """The router answered outside the contract; transient."""

    retryable = True


class RouterConfigError(ChannelError):
    """A router setting is missing or unusable; alert, retry later, never fail the session."""

    retryable = True

    def __init__(self, setting: str):
        super().__init__(f"router setting {setting} is missing or unusable")
        self.setting = setting


class HostMoved(ChannelError):
    def __init__(
        self,
        stream: str | None,
        latest_seq: int | None,
        cause: ChannelError | None = None,
        answer: dict[str, Any] | None = None,
    ):
        super().__init__("host moved to a new stream")
        self.stream = stream
        self.latest_seq = latest_seq
        self.cause = cause
        self.answer = answer


REASON_MAX = 200


def log_reason(error: ChannelError) -> str:
    """The error's message for a log line: ids, statuses, codes and type names. An ``InvalidRequest`` detail can be
    the host's free text quoting the request (a hello carries the token), so only its class is given."""
    if isinstance(error, InvalidRequest):
        return type(error).__name__
    return str(error)[:REASON_MAX] or type(error).__name__
