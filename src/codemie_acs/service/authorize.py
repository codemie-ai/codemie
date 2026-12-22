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

import inspect
from collections.abc import Callable
from types import FrameType
from typing import NoReturn

from codemie_acs.service import codes, facade
from codemie_acs.service.context import AcsContext
from codemie_acs.service.decision import AuthorizeTarget, ObjectDecision
from codemie_acs.service.errors import raise_check_failed


def _caller_of(frame: FrameType | None) -> str:
    caller = None if frame is None else frame.f_back
    if caller is None:
        return "an unknown caller"
    return f"{caller.f_globals.get('__name__', '?')}:{caller.f_lineno} in {caller.f_code.co_name}"


def authorize(  # noqa: PLR0913  # public signature set by the spec
    context: AcsContext | None,
    operation: str,
    target: AuthorizeTarget,
    *,
    not_found: Callable[[str], NoReturn] | None = None,
    denied: Callable[[], NoReturn] | None = None,
    refuse: bool = True,
) -> ObjectDecision:
    site = f"authorize {operation} at {_caller_of(inspect.currentframe())}"
    if not refuse and (not_found is not None or denied is not None):
        raise_check_failed(site, "refusal arguments with refuse off")
    decision = facade.decide(context, operation, target, site)
    if refuse and not decision.allowed:
        codes.refuse(decision, target, not_found, denied, site=site)
    return decision
