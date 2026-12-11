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

"""The typed errors of the CodeMinions session service; the router maps each one to an HTTP status.

``sessions.service`` re-exports them, so callers keep importing them from there.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from codemie.service.codeminions.channel.errors import ContractNotServed, InvalidRequest, MessageTooLarge


class CodeMinionsSessionError(Exception):
    """Base of the session service errors; the router maps each subclass to an HTTP status."""


class SessionNotFound(CodeMinionsSessionError):
    """No session with that id (404)."""


class SessionConflict(CodeMinionsSessionError):
    """The request is outside the session's allowed states, a snapshot is in progress, or a race was lost (409)."""


class SnapshotNotFound(CodeMinionsSessionError):
    """No snapshot row with that id (404)."""


class SessionTooLarge(CodeMinionsSessionError):
    """Task plus configuration exceed the E2 message limit (422)."""


class InvalidStartSetup(CodeMinionsSessionError):
    """configuration.repositories / configuration.setup cannot be sent; the message names index and field only (422)."""


class CodeMinionsUnavailable(CodeMinionsSessionError):
    """The CodeMinions runtime is missing or reports itself unavailable (503)."""

    reason = "unavailable"

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class MessageTooBig(CodeMinionsSessionError):
    """The message exceeds the channel's size limit (413)."""


class MessageInvalid(CodeMinionsSessionError):
    """The message fails the channel's schema checks (422)."""


@contextmanager
def message_refusals() -> Iterator[None]:
    """The channel's pre-write refusals of a message as the service's 413, 422, 503 (newer version) and 409 (retired)
    errors."""
    try:
        yield
    except MessageTooLarge:
        raise MessageTooBig("Message is too large") from None
    except InvalidRequest:
        raise MessageInvalid("Message is invalid") from None
    except ContractNotServed as error:
        if error.newer:
            raise CodeMinionsUnavailable("the session speaks a newer contract version than this build") from None
        raise SessionConflict("Session speaks a retired contract version and cannot take messages") from None
