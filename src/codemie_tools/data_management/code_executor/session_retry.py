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

"""Closed-session retry for the pooled sandbox: one eviction and one replacement attempt."""

import logging
from collections.abc import Callable
from typing import Any

from langchain_core.tools import ToolException

from codemie_tools.data_management.code_executor.run_observer import SandboxFailure

logger = logging.getLogger(__name__)


def environment_unavailable(detail: str) -> str:
    return f"The code execution environment is unavailable (this is not a problem with your code): {detail}"


SESSION_UNAVAILABLE_MESSAGE = environment_unavailable(
    "the code execution session could not be established. "
    "An administrator should check the code executor pods and configuration."
)


class SessionNotUsable(ToolException):
    """The pooled session was found closed before any user code was submitted; safe to retry once."""

    def __init__(self, session: Any = None) -> None:
        super().__init__(SESSION_UNAVAILABLE_MESSAGE)
        self.session = session


def run_with_session_retry(
    run_pass: Callable[[bool], str],
    evict: Callable[[Any], Any],
    user_id: str | None,
) -> str:
    """Run `run_pass(replacement)`; if its session was closed before user code ran, evict it and retry once."""
    try:
        return run_pass(False)
    except SessionNotUsable as first:
        logger.warning(f"code_executor_session_retry: user_id={user_id}, domain=code_executor")
        if first.session is not None:
            evict(first.session)
    try:
        return run_pass(True)
    except SessionNotUsable as second:
        logger.error(f"code_executor_session_retry_failed: cause={second.__cause__!r}, domain=code_executor")
        cause = second.__cause__
        if isinstance(cause, SandboxFailure):
            raise SandboxFailure(SESSION_UNAVAILABLE_MESSAGE, cause.outcome) from cause
        raise ToolException(SESSION_UNAVAILABLE_MESSAGE) from (cause or second)
