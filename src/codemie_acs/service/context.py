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

from __future__ import annotations

import threading
from collections.abc import Callable
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from enum import StrEnum

from codemie.rest_api.security.user import User
from codemie_acs.service.mode import AcsMode


class SubjectType(StrEnum):
    USER = "user"
    ANONYMOUS = "anonymous"
    SYSTEM = "system"


class AcsChannel(StrEnum):
    USER_TOKEN = "user_token"  # noqa: S105
    CLIENT_TOKEN = "client_token"  # noqa: S105
    TEAMS = "teams"
    SIGNED_LOOPBACK = "signed_loopback"
    HOSTED_APPS_GATEWAY = "hosted_apps_gateway"


@dataclass(frozen=True)
class AcsTime:
    mode: AcsMode
    epoch: int
    first_activating_epoch: int | None


class AcsTimePart:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value: AcsTime | None = None

    @property
    def value(self) -> AcsTime | None:
        return self._value

    def get_or_fill(self, read: Callable[[], AcsTime]) -> AcsTime:
        current = self._value
        if current is not None:
            return current
        value = read()
        with self._lock:
            if self._value is None:
                self._value = value
            return self._value


@dataclass(frozen=True)
class AcsContext:
    caller: User
    effective_subject: User
    correlation_id: str | None
    subject_type: SubjectType = SubjectType.USER
    credential_subject: User | None = None
    delegation_source: User | None = None
    channel: AcsChannel | None = None
    time: AcsTimePart | None = field(default_factory=AcsTimePart)


_REQUEST_CONTEXT: ContextVar[AcsContext | None] = ContextVar("acs_request_context", default=None)


def make_context(
    user: User,
    correlation_id: str | None,
    *,
    caller: User | None = None,
    channel: AcsChannel | None = None,
    stream: bool = False,
) -> AcsContext:
    if channel is None:
        channel = AcsChannel.CLIENT_TOKEN if user.client_access_token else AcsChannel.USER_TOKEN
    return AcsContext(
        caller=user if caller is None else caller,
        effective_subject=user,
        correlation_id=correlation_id,
        credential_subject=None if channel is AcsChannel.SIGNED_LOOPBACK else user,
        channel=channel,
        time=None if stream else AcsTimePart(),
    )


def set_request_context(ctx: AcsContext) -> Token:
    return _REQUEST_CONTEXT.set(ctx)


def reset_request_context(token: Token) -> None:
    _REQUEST_CONTEXT.reset(token)


def get_request_context() -> AcsContext | None:
    return _REQUEST_CONTEXT.get()
