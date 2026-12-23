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

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from codemie.configs.logger import logger
from codemie_acs.service.context import (
    AcsChannel,
    AcsContext,
    get_request_context,
    make_context,
    reset_request_context,
    set_request_context,
)

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User

__all__ = ["enter_worker_context", "subject_context"]


def enter_worker_context(*, keep_time: bool) -> None:
    context = get_request_context()
    if context is not None and not keep_time:
        context = context.without_time()
        set_request_context(context)
    _log_worker_context(context)


def _log_worker_context(context: AcsContext | None) -> None:
    if not logger.isEnabledFor(logging.DEBUG):
        return
    if context is None:
        subject, channel, correlation_id, time_part = "none", "none", "none", "none"
    else:
        subject = context.effective_subject.id
        channel = context.channel.value if context.channel is not None else "none"
        correlation_id = context.correlation_id or "none"
        time_part = "request" if context.time is not None else "none"
    logger.debug(
        f"acs_worker_context: subject={subject}, channel={channel}, correlation_id={correlation_id}, "
        f"time_part={time_part}, domain=acs"
    )


@contextmanager
def subject_context(
    user: User, correlation_id: str | None, *, channel: AcsChannel | None = None
) -> Iterator[AcsContext]:
    context = make_context(user, correlation_id, channel=channel, stream=True)
    token = set_request_context(context)
    try:
        yield context
    finally:
        reset_request_context(token)
