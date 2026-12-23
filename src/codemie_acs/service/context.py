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
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from codemie_acs.service.mode import ACTIVATED_MODES, AcsMode
from codemie_acs.vocabulary import SubjectType

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

__all__ = [
    "AcsChannel",
    "AcsContext",
    "AcsTime",
    "AcsTimePart",
    "Subject",
    "SubjectType",
    "get_request_context",
    "make_anonymous_context",
    "make_context",
    "mode_status",
    "reset_request_context",
    "set_request_context",
]

ANONYMOUS_SUBJECT_ID = "anonymous"


class AcsChannel(StrEnum):
    USER_TOKEN = "user_token"  # noqa: S105
    CLIENT_TOKEN = "client_token"  # noqa: S105
    TEAMS = "teams"
    SIGNED_LOOPBACK = "signed_loopback"
    HOSTED_APPS_GATEWAY = "hosted_apps_gateway"
    ANONYMOUS = "anonymous"
    SYSTEM = "system"


@dataclass(frozen=True)
class Subject:
    id: str
    type: SubjectType
    user: User | None = None

    def __post_init__(self) -> None:
        if (self.type is SubjectType.USER) != (self.user is not None):
            raise ValueError("a subject carries a user exactly when its type is user")


@dataclass(frozen=True)
class AcsTime:
    mode: AcsMode
    epoch: int
    first_activating_epoch: int | None
    sync_started_at: datetime | None = None


def mode_status(now: AcsTime) -> tuple[AcsMode, bool, bool]:
    after_revert = now.first_activating_epoch is not None and now.mode not in ACTIVATED_MODES
    return now.mode, after_revert, now.sync_started_at is not None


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
    caller: Subject
    effective_subject: Subject
    correlation_id: str | None
    credential_subject: Subject | None = None
    delegation_source: Subject | None = None
    channel: AcsChannel | None = None
    time: AcsTimePart | None = field(default_factory=AcsTimePart)

    @property
    def subject_type(self) -> SubjectType:
        return self.effective_subject.type

    def without_time(self) -> AcsContext:
        return cast(AcsContext, replace(self, time=None))


def _user_subject(user: User) -> Subject:
    return Subject(id=user.id, type=SubjectType.USER, user=user)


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
    subject = _user_subject(user)
    return AcsContext(
        caller=subject if caller is None else _user_subject(caller),
        effective_subject=subject,
        correlation_id=correlation_id,
        credential_subject=None if channel is AcsChannel.SIGNED_LOOPBACK else subject,
        channel=channel,
        time=None if stream else AcsTimePart(),
    )


def make_anonymous_context(correlation_id: str | None, *, stream: bool) -> AcsContext:
    subject = Subject(id=ANONYMOUS_SUBJECT_ID, type=SubjectType.ANONYMOUS)
    return AcsContext(
        caller=subject,
        effective_subject=subject,
        correlation_id=correlation_id,
        credential_subject=None,
        channel=AcsChannel.ANONYMOUS,
        time=None if stream else AcsTimePart(),
    )


def set_request_context(ctx: AcsContext) -> Token:
    return _REQUEST_CONTEXT.set(ctx)


def reset_request_context(token: Token) -> None:
    _REQUEST_CONTEXT.reset(token)


def get_request_context() -> AcsContext | None:
    return _REQUEST_CONTEXT.get()
