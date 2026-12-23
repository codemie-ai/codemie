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

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import uuid4

from codemie_acs.repository.decision_log_event import DecisionLogEvent
from codemie_acs.service.context import AcsContext, AcsTime
from codemie_acs.service.registry import admin_list_type, operation_entry
from codemie_acs.service.registry.entries import OwnedClassEntry
from codemie_acs.service.registry.event_types import DECISION_MADE, LIST_FILTERED
from codemie_acs.service.rule_revision import RULE_REVISION
from codemie_acs.vocabulary import EventVerdict, ListKind, ObjectType


class Verdict(Protocol):
    allowed: bool
    project_key: str | None
    xact_id: int | None
    snapshot: str | None
    decided_at: datetime | None


@dataclass(frozen=True)
class DecisionSite:
    context: AcsContext
    now: AcsTime
    operation: str
    target_type: ObjectType | None = None
    object_id: str | None = None


def _envelope(
    site: DecisionSite, event_type: str, occurred_at: datetime, native_verdict: EventVerdict
) -> dict[str, Any]:
    context = site.context
    entry = operation_entry(site.operation, site.target_type)
    channel = context.channel
    return {
        "event_id": str(uuid4()),
        "event_type": event_type,
        "occurred_at": occurred_at,
        "table": "decision",
        "caller_id": context.caller.id,
        "subject_id": context.effective_subject.id,
        "subject_type": context.subject_type.value,
        "channel": None if channel is None else channel.value,
        "correlation_id": context.correlation_id,
        "object_type": None if entry is None or entry.type is None else entry.type.value,
        "operation": site.operation,
        "permission": None if entry is None else entry.permission_code,
        "mode": site.now.mode.value,
        "epoch": site.now.epoch,
        "rule_revision": RULE_REVISION,
        "native_verdict": native_verdict.value,
    }


def decision_event(site: DecisionSite, verdict: Verdict, started_at: datetime) -> DecisionLogEvent:
    occurred_at = verdict.decided_at if verdict.decided_at is not None else started_at
    return DecisionLogEvent(
        **_envelope(site, DECISION_MADE, occurred_at, EventVerdict.ALLOW if verdict.allowed else EventVerdict.DENY),
        object_id=site.object_id,
        project_key=verdict.project_key,
        xact_id=None if verdict.xact_id is None else str(verdict.xact_id),
        snapshot=verdict.snapshot,
    )


def error_event(site: DecisionSite, started_at: datetime) -> DecisionLogEvent:
    return DecisionLogEvent(**_envelope(site, DECISION_MADE, started_at, EventVerdict.ERROR), object_id=site.object_id)


def list_filters(site: DecisionSite, target: ObjectType | OwnedClassEntry) -> dict[str, str]:
    if isinstance(target, OwnedClassEntry):
        return {"owned_class": target.table.name, "operation": site.operation, "list_kind": ListKind.OWNED_LIST.value}
    kind = ListKind.ADMIN_LIST if admin_list_type(site.operation) is not None else ListKind.TYPE_LIST
    return {"type": target.value, "operation": site.operation, "list_kind": kind.value}


def list_event(
    site: DecisionSite,
    target: ObjectType | OwnedClassEntry,
    occurred_at: datetime,
    native_verdict: EventVerdict = EventVerdict.ALLOW,
) -> DecisionLogEvent:
    return DecisionLogEvent(
        **_envelope(site, LIST_FILTERED, occurred_at, native_verdict),
        list_filters=list_filters(site, target),
    )
