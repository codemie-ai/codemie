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

"""Registry of external agent kinds: assistant types that do not run on the LangGraph agent.

Each kind lists the run paths it supports. Every run path calls `ensure_runs` once; a kind that does not
run on the path is refused with a 400 that carries the reason.

A kind outside the assistant-owned types is registered by the product that owns it (`register`), with the hooks
the assistant side calls instead of naming the type. A2A is registered here. A row or reserved config field whose
kind is not registered raises `UnregisteredAssistantKind` (500) instead of being treated as a regular assistant.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import ASSISTANT_OWNED_TYPES, RESERVED_CONFIG_FIELDS, AssistantType

if TYPE_CHECKING:
    from codemie.rest_api.security.user import User
    from codemie.service.assistant.subagent_build import BuildChannel


class RunPath(StrEnum):
    chat = "chat"
    evaluate = "evaluate"
    subagent = "subagent"
    workflow = "workflow"
    a2a_server = "a2a_server"
    health = "health"


@dataclass(frozen=True)
class ExternalAgentKind:
    name: str
    runs_on: frozenset[RunPath]
    reason: str
    publish_refusal: str | None = None
    config_field: str | None = None  # reserved assistant field holding the kind's config
    normalize: Callable[[Any], None] | None = None  # type-derivation side effects
    request_check: Callable[[Any, set[str]], None] | None = None  # request-only: raises ValueError -> 422
    requirement_error: Callable[[Any], str | None] | None = None  # save-time "config required"
    check_settings: Callable[[Any, User, str | None], None] | None = None  # create, update, restore
    setting_ids: Callable[[Any], list[str]] | None = None  # share and export id collection
    export_fields: Callable[[Any, dict[str, str]], dict[str, Any]] | None = None  # IaC fragment


class ExternalAgentRefused(ExtendedHTTPException):
    """The assistant's kind does not run on the requested path."""

    def __init__(self, reason: str, **extra_details: Any) -> None:
        super().__init__(code=400, message=reason, details={"reason": reason, **extra_details})
        Exception.__init__(self, reason)


class UnregisteredAssistantKind(ExtendedHTTPException):
    """An assistant type or reserved config field that no registered kind owns: a wiring fault, never a 422."""

    def __init__(self, details: str) -> None:
        super().__init__(
            code=500,
            message="Assistant kind is not registered",
            details=details,
            help="The service that owns this assistant type did not register it at startup.",
        )
        Exception.__init__(self, details)


# Assistant types that only a registered kind serves; any other type value is the assistant side's own or unknown.
_EXTERNAL_VALUES = frozenset(assistant_type.value for assistant_type in set(AssistantType) - ASSISTANT_OWNED_TYPES)

_KINDS: dict[str, ExternalAgentKind] = {
    AssistantType.A2A.value: ExternalAgentKind(
        name=AssistantType.A2A.value,
        runs_on=frozenset(RunPath),
        reason="A2A assistants run on every path",
    ),
}


def register(kind: ExternalAgentKind) -> None:
    """Register `kind`, replacing an earlier entry of the same name.

    Raises ValueError for a `config_field` that is not a reserved assistant field, and for a kind with a
    `config_field` but no `check_settings` or `setting_ids`.
    """
    if kind.config_field is not None:
        if kind.config_field not in RESERVED_CONFIG_FIELDS:
            raise ValueError(
                f"Kind {kind.name!r}: config_field {kind.config_field!r} is not one of {RESERVED_CONFIG_FIELDS}"
            )
        missing = [hook for hook in ("check_settings", "setting_ids") if getattr(kind, hook) is None]
        if missing:
            raise ValueError(f"Kind {kind.name!r} has config_field {kind.config_field!r} but no {', '.join(missing)}")
    _KINDS[kind.name] = kind


def _unregistered(details: str) -> UnregisteredAssistantKind:
    logger.error(f"Unregistered assistant kind: {details}")
    return UnregisteredAssistantKind(details)


def kind_of(assistant: Any) -> ExternalAgentKind | None:
    """The external agent kind of an assistant, or None for a regular one.

    Raises `UnregisteredAssistantKind` for an assistant type outside the assistant-owned ones that no kind is
    registered for.
    """
    value = getattr(assistant, "type", None)
    value = getattr(value, "value", value)
    if not isinstance(value, str):
        return None
    kind = _KINDS.get(value)
    if kind is None and value in _EXTERNAL_VALUES:
        raise _unregistered(f"type={value} assistant_id={getattr(assistant, 'id', None)}")
    return kind


def kind_for_field(field: str) -> ExternalAgentKind:
    """The registered kind that owns the reserved config field `field`; raises `UnregisteredAssistantKind` if none."""
    for kind in _KINDS.values():
        if kind.config_field == field:
            return kind
    raise _unregistered(f"config_field={field}")


def config_owners(source: Any) -> list[ExternalAgentKind]:
    """The kinds owning the reserved config fields that hold a value on `source` (read by field, whatever its type).

    Raises `UnregisteredAssistantKind` for a field that holds a value and has no owner.
    """
    return [kind_for_field(field) for field in RESERVED_CONFIG_FIELDS if getattr(source, field, None) is not None]


def reserved_config_values(read: Callable[[str], Any]) -> dict[str, Any]:
    """Every reserved config field with the value `read` gives for it, for a copy such as a version save.

    Raises `UnregisteredAssistantKind` for a field that holds a value and has no owner, so it is never dropped.
    """
    values = {field: read(field) for field in RESERVED_CONFIG_FIELDS}
    for field, value in values.items():
        if value is not None:
            kind_for_field(field)
    return values


def ensure_runs(assistant: Any, path: RunPath) -> None:
    kind = kind_of(assistant)
    if kind is None or path in kind.runs_on:
        return
    raise ExternalAgentRefused(kind.reason)


def ensure_publishable(assistant: Any) -> None:
    kind = kind_of(assistant)
    if kind is None or kind.publish_refusal is None:
        return
    raise ExternalAgentRefused(kind.publish_refusal, assistant_id=getattr(assistant, "id", None))


def path_for_build(channel: BuildChannel | None, is_subagent: bool) -> RunPath | None:
    """The run path a root-agent build serves, or None where the chat path already asked."""
    from codemie.service.assistant.subagent_build import BuildChannel

    if is_subagent:
        return RunPath.subagent
    if channel is BuildChannel.A2A:
        return RunPath.a2a_server
    if channel is BuildChannel.HEALTH_CHECK:
        return RunPath.health
    if channel is BuildChannel.WORKFLOW:
        return RunPath.workflow
    if channel in (
        BuildChannel.STREAM,
        BuildChannel.RESUME,
        BuildChannel.HEDGED,
        BuildChannel.SYNC,
        BuildChannel.BACKGROUND,
    ):
        return None
    return RunPath.chat
