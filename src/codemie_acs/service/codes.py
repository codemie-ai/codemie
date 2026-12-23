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

from collections.abc import Callable, Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import NoReturn

from codemie.core.exceptions import ExtendedHTTPException
from codemie_acs.service.decision import AuthorizeTarget, ObjectDecision
from codemie_acs.service.errors import AcsNotFoundError, raise_check_failed
from codemie_acs.service.mode import ACTIVATED_MODES
from codemie_acs.vocabulary import TargetKind

ACCESS_DENIED_MESSAGE = "Access denied"
ACCESS_DENIED_HELP = (
    "Please ensure you have the correct role or permissions assigned to your account. "
    "If you believe this is an error, contact your system administrator."
)
READ_ONLY_MODE_MESSAGE = "Access control is read-only in the current mode."
READ_ONLY_MODE_HELP = "Native access changes are accepted after activation."
MODE_CHANGED_MESSAGE = "Access settings changed. Your change wasn't saved."
MODE_CHANGED_HELP = "Reload and try again."


class AcsCode(StrEnum):
    ACCESS_DENIED = "access_denied"
    READ_ONLY_MODE = "read_only_mode"
    STALE_ACCESS_LIST = "stale_access_list"
    STALE_HISTORY = "stale_history"
    TURN_IN_PROGRESS = "turn_in_progress"
    GUARD_REJECTED = "guard_rejected"
    TRANSFER_PINNED = "transfer_pinned"
    MODE_CHANGED = "mode_changed"


ACS_CODES: Mapping[AcsCode, int] = MappingProxyType(
    {
        AcsCode.ACCESS_DENIED: 403,
        AcsCode.READ_ONLY_MODE: 409,
        AcsCode.STALE_ACCESS_LIST: 409,
        AcsCode.STALE_HISTORY: 409,
        AcsCode.TURN_IN_PROGRESS: 409,
        AcsCode.GUARD_REJECTED: 403,
        AcsCode.TRANSFER_PINNED: 409,
        AcsCode.MODE_CHANGED: 409,
    }
)


class AcsDenialError(ExtendedHTTPException):
    def __init__(self, acs_code: AcsCode, message: str, help_text: str) -> None:
        super().__init__(
            code=ACS_CODES[acs_code], message=message, details={"acs_code": acs_code.value}, help=help_text
        )


def raise_acs_code(code: AcsCode, message: str, help_text: str) -> NoReturn:
    raise AcsDenialError(code, message, help_text)


def _not_found(object_id: str, not_found: Callable[[str], NoReturn] | None) -> NoReturn:
    if not_found is None:
        raise AcsNotFoundError
    not_found(object_id)


def _denied(denied: Callable[[], NoReturn] | None) -> NoReturn:
    if denied is None:
        raise_acs_code(AcsCode.ACCESS_DENIED, ACCESS_DENIED_MESSAGE, ACCESS_DENIED_HELP)
    denied()


def _hides_target(decision: ObjectDecision, kind: TargetKind) -> bool:
    if kind is TargetKind.OBJECT:
        return not decision.verbs
    if kind is TargetKind.OWNED:
        return not decision.has_path
    return False


def refuse(
    decision: ObjectDecision,
    target: AuthorizeTarget,
    not_found: Callable[[str], NoReturn] | None,
    denied: Callable[[], NoReturn] | None,
    *,
    site: str,
) -> NoReturn:
    object_id = "" if target is None else target.refusal_id
    kind = TargetKind.NONE if target is None else target.kind
    hidden = _hides_target(decision, kind)
    if decision.mode not in ACTIVATED_MODES:
        if not decision.found or (not_found is None and hidden):
            _not_found(object_id, not_found)
        else:
            _denied(denied)
    elif kind in (TargetKind.OBJECT, TargetKind.OWNED) and (not decision.found or hidden):
        _not_found(object_id, not_found)
    else:
        raise_acs_code(AcsCode.ACCESS_DENIED, ACCESS_DENIED_MESSAGE, ACCESS_DENIED_HELP)
    raise_check_failed(site, "refusal without a response")
