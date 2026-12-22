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

import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from codemie_acs.service.context import (
    AcsChannel,
    AcsContext,
    Subject,
    SubjectType,
    reset_request_context,
    set_request_context,
)
from codemie_acs.service.errors import raise_check_failed
from codemie_acs.service.registry import system_authority

__all__ = ["system_context"]


@contextmanager
def system_context(label: str) -> Iterator[AcsContext]:
    if system_authority(label) is None:
        raise_check_failed("system_context", "unknown system label")
    subject = Subject(label, SubjectType.SYSTEM, None)
    context = AcsContext(
        caller=subject,
        effective_subject=subject,
        correlation_id=str(uuid.uuid4()),
        credential_subject=None,
        delegation_source=None,
        channel=AcsChannel.SYSTEM,
        time=None,
    )
    token = set_request_context(context)
    try:
        yield context
    finally:
        reset_request_context(token)
