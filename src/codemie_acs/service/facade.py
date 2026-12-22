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

from collections.abc import Callable
from dataclasses import replace
from typing import Protocol

from codemie.clients.postgres import get_session
from codemie_acs.repository.mode import read_mode_row
from codemie_acs.service.context import AcsContext, AcsTime, AcsTimePart
from codemie_acs.service.decision import Governed, ListAccess, ObjectDecision, ObjectVerdict, Target
from codemie_acs.service.errors import AcsError, raise_check_failed
from codemie_acs.service.mode import ACTIVATED_MODES, AcsMode
from codemie_acs.service.registry import LISTED_TYPES, object_operation_verb, operation_verb, registration_for
from codemie_acs.vocabulary import ObjectType


class AcsFacade(Protocol):
    def check_object(self, context: AcsContext, operation: str, target: Target, model: Governed) -> ObjectVerdict: ...

    def list_access(
        self, context: AcsContext, target_type: ObjectType, operation: str, model: Governed
    ) -> ListAccess: ...


class Seam(AcsFacade, Protocol):
    def time(self) -> AcsTime: ...


_implementations: dict[AcsMode, AcsFacade] = {}

active_seam: Seam | None = None


def register_implementation(mode: AcsMode, implementation: AcsFacade) -> None:
    _implementations[mode] = implementation


def implementation(mode: AcsMode) -> AcsFacade | None:
    return _implementations.get(mode)


def read_time(site: str) -> AcsTime:
    try:
        with get_session() as session:
            row = read_mode_row(session)
    except Exception as exc:
        raise_check_failed(site, "mode read failed", exc)
    if row is None:
        raise_check_failed(site, "mode row missing")
    try:
        mode = AcsMode(row.mode)
    except ValueError:
        raise_check_failed(site, f"unknown mode {row.mode!r}")
    return AcsTime(mode, row.epoch, row.first_activating_epoch)


def _select_implementation(context: AcsContext, site: str) -> tuple[AcsFacade, AcsContext, AcsTime]:
    time_part = context.time or AcsTimePart()
    if time_part is not context.time:
        context = replace(context, time=time_part)
    seam = active_seam
    if seam is not None:
        return seam, context, time_part.get_or_fill(seam.time)
    now = time_part.get_or_fill(lambda: read_time(site))
    selected = _implementations.get(now.mode)
    if selected is None:
        raise_check_failed(site, f"no implementation for mode {now.mode}")
    return selected, context, now


def _require_context(context: AcsContext | None, site: str) -> AcsContext:
    if context is None:
        raise_check_failed(site, "no request context")
    return context


def _require_object_operation(
    context: AcsContext | None, target_type: ObjectType, operation: str, site: str
) -> AcsContext:
    context = _require_context(context, site)
    if object_operation_verb(target_type, operation) is None:
        raise_check_failed(site, f"no check for {target_type} {operation}")
    return context


def _require_list_operation(
    context: AcsContext | None, model: Governed, operation: str, site: str
) -> tuple[AcsContext, ObjectType]:
    context = _require_context(context, site)
    registration = registration_for(model)
    if registration is None:
        raise_check_failed(site, "model has no registration")
    if registration.type not in LISTED_TYPES or operation_verb(registration.type, operation) is None:
        raise_check_failed(site, f"no check for {registration.type} {operation}")
    return context, registration.type


def _within_contract[T](mode: AcsMode, site: str, cause: str, call: Callable[[], T]) -> T:
    if mode not in ACTIVATED_MODES:
        return call()
    try:
        return call()
    except AcsError:
        raise
    except Exception as exc:
        raise_check_failed(site, cause, exc)


def check(context: AcsContext | None, operation: str, target: Target, site: str, *, model: Governed) -> ObjectDecision:
    context = _require_object_operation(context, target.type, operation, site)
    selected, use_context, now = _select_implementation(context, site)
    verdict = _within_contract(
        now.mode, site, "object check failed", lambda: selected.check_object(use_context, operation, target, model)
    )
    return ObjectDecision(verdict.object, verdict.found, verdict.verbs, verdict.allowed, mode=now.mode)


def visible(context: AcsContext | None, operation: str, site: str, *, model: Governed) -> ListAccess:
    context, target_type = _require_list_operation(context, model, operation, site)
    selected, use_context, now = _select_implementation(context, site)
    return _within_contract(
        now.mode, site, "list check failed", lambda: selected.list_access(use_context, target_type, operation, model)
    )
