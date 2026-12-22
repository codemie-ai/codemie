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

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import Protocol

from sqlalchemy.orm import Session

from codemie.clients.postgres import get_session
from codemie_acs.repository.list_timeout import StatementTimeoutNotSet, StatementTimeoutStopped
from codemie_acs.repository.mode import read_mode_row
from codemie_acs.service.context import AcsContext, AcsTime, AcsTimePart, mode_status
from codemie_acs.service.decision import (
    AcsVerbs,
    AuthorizeTarget,
    Capabilities,
    Governed,
    HeldPermissions,
    NO_HOOK,
    ListAccess,
    ListHook,
    ListText,
    ObjectDecision,
    ObjectTarget,
    ObjectVerdict,
    OwnedTarget,
    OwnedVerdict,
    PageReader,
    PageRow,
    ProjectTarget,
    Target,
)
from codemie_acs.service.errors import AcsError, NoCheckError, raise_check_failed
from codemie_acs.service.mode import ACTIVATED_MODES, AcsMode
from codemie_acs.service.registry import (
    admin_list_type,
    context_target,
    list_operation,
    named_operation,
    object_operation_verb,
    owned_class_for,
    registration_for,
)
from codemie_acs.service.registry.entries import OwnedClassEntry
from codemie_acs.vocabulary import ObjectType, TargetKind

NO_SEAM_RULE = "no seam rule"
NO_PAGE_READER = "no page reader"
PAGE_READ_FAILED = "page read failed"


class AcsFacade(Protocol):
    def check_object(self, context: AcsContext, operation: str, target: Target, model: Governed) -> ObjectVerdict: ...

    def check_context(self, context: AcsContext, operation: str, project_name: str | None) -> bool: ...

    def check_owned(
        self, context: AcsContext, operation: str, target: OwnedTarget, owned: OwnedClassEntry
    ) -> OwnedVerdict: ...

    def list_access(
        self, context: AcsContext, target: ObjectType | OwnedClassEntry, operation: str, model: Governed
    ) -> ListAccess: ...

    def list_text(
        self, context: AcsContext, target: ObjectType | OwnedClassEntry, operation: str, model: Governed
    ) -> ListText: ...

    def held_permissions(self, context: AcsContext, project_name: str | None) -> HeldPermissions: ...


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
    return AcsTime(mode, row.epoch, row.first_activating_epoch, row.sync_started_at)


def _time_and_seam(context: AcsContext, site: str) -> tuple[AcsContext, AcsTime, Seam | None]:
    time_part = context.time or AcsTimePart()
    if time_part is not context.time:
        context = replace(context, time=time_part)
    seam = active_seam
    if seam is not None:
        return context, time_part.get_or_fill(seam.time), seam
    return context, time_part.get_or_fill(lambda: read_time(site)), None


def _registered_implementation(mode: AcsMode, site: str) -> AcsFacade:
    selected = _implementations.get(mode)
    if selected is None:
        raise_check_failed(site, f"no implementation for mode {mode}")
    return selected


def _select_implementation(context: AcsContext, site: str) -> tuple[AcsFacade, AcsContext, AcsTime]:
    context, now, seam = _time_and_seam(context, site)
    if seam is not None:
        return seam, context, now
    return _registered_implementation(now.mode, site), context, now


def _require_context(context: AcsContext | None, site: str) -> AcsContext:
    if context is None:
        raise_check_failed(site, "no request context")
    return context


def _require_user(context: AcsContext, site: str) -> None:
    if context.effective_subject.user is None:
        raise_check_failed(site, "subject has no user")


def _require_object_operation(target_type: ObjectType, operation: str, site: str) -> None:
    if object_operation_verb(target_type, operation) is None:
        raise_check_failed(site, f"no check for {target_type} {operation}")


def _is_list_of(target_type: ObjectType, operation: str) -> bool:
    return operation == list_operation(target_type) or admin_list_type(operation) is target_type


def _list_target(model: Governed, operation: str) -> ObjectType | OwnedClassEntry | None:
    registration = registration_for(model)
    if registration is not None and _is_list_of(registration.type, operation):
        return registration.type
    owned = owned_class_for(model)
    if owned is not None and operation in owned.operations:
        return owned
    return None


def _require_list_operation(
    context: AcsContext | None, model: Governed, operation: str, site: str
) -> tuple[AcsContext, ObjectType | OwnedClassEntry]:
    context = _require_context(context, site)
    target = _list_target(model, operation)
    if target is None:
        raise_check_failed(site, f"no list check for {operation} on {model.__name__}")
    return context, target


def _within_contract[T](mode: AcsMode, site: str, cause: str, call: Callable[[], T]) -> T:
    if mode not in ACTIVATED_MODES:
        return call()
    try:
        return call()
    except AcsError:
        raise
    except Exception as exc:
        raise_check_failed(site, cause, exc)


def _object_verdict(context: AcsContext, operation: str, target: Target, model: Governed, site: str) -> ObjectDecision:
    _require_object_operation(target.type, operation, site)
    selected, use_context, now = _select_implementation(context, site)
    verdict = _decided(
        now.mode, site, "object check failed", lambda: selected.check_object(use_context, operation, target, model)
    )
    return ObjectDecision(verdict.object, verdict.found, verdict.verbs, verdict.allowed, mode=now.mode)


def check(context: AcsContext | None, operation: str, target: Target, site: str, *, model: Governed) -> ObjectDecision:
    context = _require_context(context, site)
    _require_user(context, site)
    return _object_verdict(context, operation, target, model, site)


def _naming_the_site(site: str, hook: ListHook) -> ListHook:
    if hook is NO_HOOK:
        return hook

    @contextmanager
    def named(session: Session) -> Iterator[None]:
        try:
            with hook(session):
                yield
        except StatementTimeoutStopped as exc:
            raise_check_failed(site, "list statement timed out", exc)
        except StatementTimeoutNotSet as exc:
            raise_check_failed(site, "list statement timeout not set", exc)

    return named


class _SiteReader:
    def __init__(self, mode: AcsMode, site: str, reader: PageReader | None) -> None:
        self._mode = mode
        self._site = site
        self._reader = reader

    def user_abilities(self, rows: Sequence[PageRow]) -> list[list[str]]:
        return _decided(self._mode, self._site, PAGE_READ_FAILED, lambda: self._read().user_abilities(rows))

    def verbs(self, rows: Sequence[PageRow]) -> list[AcsVerbs]:
        return _decided(self._mode, self._site, PAGE_READ_FAILED, lambda: self._read().verbs(rows))

    def _read(self) -> PageReader:
        if self._reader is None:
            raise NoCheckError(NO_PAGE_READER)
        return self._reader


def visible(context: AcsContext | None, operation: str, site: str, *, model: Governed) -> ListAccess:
    context, target = _require_list_operation(context, model, operation, site)
    _require_user(context, site)
    selected, use_context, now = _select_implementation(context, site)
    access = _decided(
        now.mode, site, "list check failed", lambda: selected.list_access(use_context, target, operation, model)
    )
    return _for_site(access, now.mode, site)


def list_text(context: AcsContext | None, operation: str, site: str, *, model: Governed) -> ListText:
    context, target = _require_list_operation(context, model, operation, site)
    _require_user(context, site)
    selected, use_context, now = _select_implementation(context, site)
    text = _decided(
        now.mode, site, "list text failed", lambda: selected.list_text(use_context, target, operation, model)
    )
    return _for_site(text, now.mode, site)


def _for_site[A: (ListAccess, ListText)](access: A, mode: AcsMode, site: str) -> A:
    return replace(
        access,
        page_reader=_SiteReader(mode, site, access.page_reader),
        hook=_naming_the_site(site, access.hook),
    )


def page_user_abilities(access: ListAccess | ListText, rows: Sequence[PageRow]) -> list[list[str]]:
    return access.page_reader.user_abilities(rows)


def page_row_verbs(access: ListAccess | ListText, rows: Sequence[PageRow]) -> list[AcsVerbs]:
    return access.page_reader.verbs(rows)


def _decided[T](mode: AcsMode, site: str, cause: str, call: Callable[[], T]) -> T:
    def run() -> T:
        try:
            return call()
        except NoCheckError as exc:
            raise_check_failed(site, exc.cause)

    return _within_contract(mode, site, cause, run)


def _context_decision(context: AcsContext, operation: str, project_name: str | None, site: str) -> ObjectDecision:
    selected, use_context, now = _select_implementation(context, site)
    allowed = _decided(
        now.mode, site, "context check failed", lambda: selected.check_context(use_context, operation, project_name)
    )
    return ObjectDecision(None, True, frozenset(), bool(allowed), mode=now.mode)


def _object_decision(context: AcsContext, operation: str, target: ObjectTarget, site: str) -> ObjectDecision:
    registration = registration_for(target.model)
    if registration is None:
        raise_check_failed(site, "model has no registration")
    object_target = Target(registration.type, target.id, registration.id_column.name)
    return _object_verdict(context, operation, object_target, target.model, site)


def _owned_decision(context: AcsContext, operation: str, target: OwnedTarget, site: str) -> ObjectDecision:
    owned = owned_class_for(target.model)
    if owned is None:
        raise_check_failed(site, "model has no owned-record class")
    if operation not in owned.operations:
        raise_check_failed(site, f"no owned-record check for {operation}")
    selected, use_context, now = _select_implementation(context, site)
    verdict = _decided(
        now.mode, site, "owned-record check failed", lambda: selected.check_owned(use_context, operation, target, owned)
    )
    return ObjectDecision(None, verdict.found, frozenset(), verdict.allowed, mode=now.mode, has_path=verdict.has_path)


def decide(context: AcsContext | None, operation: str, target: AuthorizeTarget, site: str) -> ObjectDecision:
    context = _require_context(context, site)
    match target:
        case ObjectTarget():
            return _object_decision(context, operation, target, site)
        case OwnedTarget():
            return _owned_decision(context, operation, target, site)
        case ProjectTarget():
            if context_target(operation) is not TargetKind.PROJECT:
                raise_check_failed(site, f"no project check for {operation}")
            return _context_decision(context, operation, target.name, site)
    if target is not None:
        raise_check_failed(site, f"no check for a target of {type(target).__name__}")
    if context_target(operation) is not TargetKind.NONE:
        raise_check_failed(site, f"no check with no target for {operation}")
    return _context_decision(context, operation, None, site)


def gate_operation(permission: str) -> str | None:
    operation = named_operation(permission)
    if operation is None or context_target(operation) is not TargetKind.NONE:
        return None
    return operation


def gate_decision(context: AcsContext | None, permission: str, site: str) -> ObjectDecision:
    context = _require_context(context, site)
    operation = gate_operation(permission)
    if operation is None:
        raise_check_failed(site, f"no gate for {permission}")
    return _context_decision(context, operation, None, site)


def capabilities(context: AcsContext | None, project_name: str | None, site: str) -> Capabilities:
    context = _require_context(context, site)
    _require_user(context, site)
    context, now, seam = _time_and_seam(context, site)
    deciding = AcsMode.LEGACY if now.mode is AcsMode.SHADOW else now.mode
    selected = seam if seam is not None else _registered_implementation(deciding, site)
    held = _decided(
        now.mode, site, "capabilities check failed", lambda: selected.held_permissions(context, project_name)
    )
    mode, after_revert, sync_started = mode_status(now)
    return Capabilities(
        mode=mode,
        after_revert=after_revert,
        sync_started=sync_started,
        permissions=tuple(sorted(held.permissions)),
        scoped=tuple((code, tuple(sorted(held.scoped[code]))) for code in sorted(held.scoped)),
    )
