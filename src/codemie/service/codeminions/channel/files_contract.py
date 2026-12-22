# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""The sandbox file contract adapter (EPMCDME-18557, AC18).

The runtime's workspace wire shapes are pinned in the vendored contract (``session.workspace.put/delete/snapshot``
in e2-messages, the ``workspace.file.*`` and ``workspace.snapshot`` events in e3-events, the ``put_failed`` code in
``message.refused``, the ``file`` marker in the hello answer's ``parts``, and ``host.limits``). This module validates
every payload against those schemas and adds only the invariants the schemas leave open (a relative path, a lowercase
sha256, a chunk position). Builders emit exactly the listed fields; nothing here carries a blob URL, a token or a
setting (P1-R10). Version is the sha256; there is no op_id, no integer version and no ``op.result``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from typing import Any, Literal

from jsonschema import ValidationError

from codemie.clients.codeminions_contract.contract import E2_MESSAGES, Contract, load

FILE_PART = "file"  # the part type, and the hello answer's capability marker in ``parts`` (pinned in e2-hello)
WORKSPACE_ROOT = "/var/work/workspace"  # sandbox paths on the wire are absolute, or relative to this root for puts

# Message kinds this adapter owns; their payload schemas are the vendored e2-messages $defs.
PUT = "session.workspace.put"
DELETE = "session.workspace.delete"
SNAPSHOT = "session.workspace.snapshot"
FILE_KINDS = frozenset({PUT, DELETE, SNAPSHOT})

# Event kinds the runtime emits for the sync and the snapshot answer.
EVENT_PUT = "workspace.file.put"
EVENT_DELETED = "workspace.file.deleted"
EVENT_CHANGED = "workspace.file.changed"
EVENT_SKIPPED = "workspace.file.skipped"
EVENT_SNAPSHOT = "workspace.snapshot"
REFUSAL_PUT_FAILED = "put_failed"  # a message.refused code (e3 ``message.refused``); the put names its file_id
SKIP_REASONS = frozenset({"size", "symlink", "secret", "budget"})  # documented in e3 ``workspace.file.skipped``

_SHA256 = re.compile(r"[0-9a-f]{64}")
_MiB = 1024 * 1024


class FileContractError(ValueError):
    """A file message or event does not match the adapter's shape. Names the field, never the value."""


@dataclass(frozen=True)
class WorkspaceLimits:
    """The named limits of the file contract: the pinned ``host.limits`` workspace values (vendored index.json, mapped
    name by name in ``tests/.../test_contract_pin.py``)."""

    put_max_bytes: int = 100 * _MiB
    sync_max_bytes: int = 32 * _MiB
    max_files: int = 5000
    max_incomplete_puts: int = 4
    staging_max_bytes: int = 256 * _MiB
    sync_budget_events: int = 2000
    sync_budget_bytes: int = 48 * _MiB


LIMITS = WorkspaceLimits()


@cache
def _contract() -> Contract:
    """The vendored contract version this adapter speaks (the one ``contract.current`` names)."""
    return load(1)


def _defined(schema_file: str, kind: str) -> dict[str, Any]:
    """The vendored schema of one kind: its ``$defs`` entry, which the PIN gate guarantees is present."""
    return _contract().schemas[schema_file]["$defs"][kind]


def _validate_message(kind: str, payload: dict[str, Any]) -> None:
    """The vendored e2-messages schema of a file message payload."""
    try:
        _contract().check_payload(kind, payload)
    except ValidationError:
        raise FileContractError(f"payload of {kind} breaks its vendored schema") from None


def _validate_event(kind: str, payload: dict[str, Any]) -> None:
    """The vendored e3-events schema of a file event payload."""
    try:
        _contract().check_event_payload(kind, payload)
    except ValidationError:
        raise FileContractError(f"payload of {kind} breaks its vendored schema") from None


def supports_files(hello: Any) -> bool:
    """Whether a hello answer carries the ``file`` marker in ``parts``. Absent ``parts`` is a text-only runtime."""
    return FILE_PART in tuple(getattr(hello, "parts", None) or ())


# --- builders --------------------------------------------------------------------------------------------------------


def file_part(*, path: str | None = None, name: str | None = None) -> dict[str, str]:
    """The ``file`` part of a message: ``path`` is the final absolute sandbox path, ``name`` the display name."""
    part: dict[str, str] = {"type": FILE_PART}
    if path is not None:
        part["path"] = _absolute(path, "path")
    if name is not None:
        part["name"] = name
    return part


def put_payload(  # noqa: PLR0913  # the put's wire fields, one keyword each
    *,
    file_id: str,
    path: str,
    part: int,
    parts: int,
    sha256: str,
    data: str,
    confirmed_sha256: str | None = None,
) -> dict[str, Any]:
    """``session.workspace.put``: one base64 chunk of a gzip file, ``path`` relative to the workspace root."""
    payload: dict[str, Any] = {
        "file_id": file_id,
        "path": _relative(path, "path"),
        "part": part,
        "parts": parts,
        "sha256": _sha(sha256, "sha256"),
        "data": data,
    }
    if confirmed_sha256 is not None:
        payload["confirmed_sha256"] = _sha(confirmed_sha256, "confirmed_sha256")
    _check_put(payload)
    return payload


def delete_payload(*, path: str, confirmed_sha256: str | None = None) -> dict[str, Any]:
    """``session.workspace.delete``: ``path`` relative to the workspace root. A stale ``confirmed_sha256`` keeps the
    file and the runtime answers with a ``workspace.file.changed`` (conflict)."""
    payload: dict[str, Any] = {"path": _relative(path, "path")}
    if confirmed_sha256 is not None:
        payload["confirmed_sha256"] = _sha(confirmed_sha256, "confirmed_sha256")
    return payload


def snapshot_payload() -> dict[str, Any]:
    """``session.workspace.snapshot`` carries no payload; the answer is a ``workspace.snapshot`` event."""
    return {}


def check_payload(kind: str, payload: Any) -> None:
    """Validate a file message payload: the vendored schema, no field beyond its properties, and the adapter's
    invariants. Raises ``FileContractError`` naming the field that failed."""
    if not isinstance(payload, dict):
        raise FileContractError(f"payload of {kind} is not an object")
    if kind == PUT:
        _check_put(payload)
    elif kind == DELETE:
        _exact(payload, {"path"}, kind)
        _validate_message(kind, payload)
        _relative(payload["path"], "path")
        if "confirmed_sha256" in payload:
            _sha(payload["confirmed_sha256"], "confirmed_sha256")
    elif kind == SNAPSHOT:
        _exact(payload, set(), kind)
        _validate_message(kind, payload)
    else:
        raise FileContractError(f"{kind} is not a file message")


def _check_put(payload: dict[str, Any]) -> None:
    _exact(payload, {"file_id", "path", "part", "parts", "sha256", "data"}, PUT)
    _validate_message(PUT, payload)
    _str(payload["file_id"], "file_id")
    _relative(payload["path"], "path")
    _chunk(payload["part"], payload["parts"])
    _sha(payload["sha256"], "sha256")
    _str(payload["data"], "data")
    if "confirmed_sha256" in payload:
        _sha(payload["confirmed_sha256"], "confirmed_sha256")


# --- events and refusals ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FilePut:
    """``workspace.file.put``: a put landed at ``path`` (the final absolute path, a free name) with ``sha256``."""

    file_id: str
    path: str
    sha256: str


@dataclass(frozen=True)
class FileDeleted:
    path: str


@dataclass(frozen=True)
class FileChanged:
    """``workspace.file.changed``: the sandbox's content of ``path`` (one gzip chunk of it)."""

    path: str
    size: int
    sha256: str
    part: int
    parts: int
    data: str


@dataclass(frozen=True)
class FileSkipped:
    path: str
    reason: Literal["size", "symlink", "secret", "budget"]
    limit: int | None


@dataclass(frozen=True)
class SnapshotEntry:
    path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class WorkspaceSnapshot:
    files: tuple[SnapshotEntry, ...]
    part: int
    parts: int
    request_id: str | None = None  # the message id of the snapshot request it answers; None for an unrequested listing


@dataclass(frozen=True)
class PutFailed:
    """The refusal ``put_failed``: the put named ``file_id`` was refused by the sandbox."""

    file_id: str


FileEvent = FilePut | FileDeleted | FileChanged | FileSkipped | WorkspaceSnapshot


def parse_event(kind: str, payload: Any) -> FileEvent | None:
    """A file event of the sync or the snapshot answer, or None for a kind this adapter does not own. Raises
    ``FileContractError`` when a file event does not have its shape."""
    if kind not in _EVENT_PARSERS:
        return None
    if not isinstance(payload, dict):
        raise FileContractError(f"payload of {kind} is not an object")
    _validate_event(kind, payload)
    return _EVENT_PARSERS[kind](payload)


def parse_refusal(
    body: Any,
    *,
    message_id: str | None = None,
    file_for_message: Callable[[str], str | None] | None = None,
) -> PutFailed | None:
    """The ``put_failed`` refusal of one file, or None for another refusal code.

    The vendored contract documents ``put_failed`` in ``message.refused`` with no file id in the error: the refusal
    names the put by the ``message_id`` of the put message it refused. ``file_for_message`` maps such a message id to
    the file id of the put it carried. A body that carries a ``file_id`` is accepted as it is. A refusal whose message
    matches no put is a ``FileContractError``."""
    if not isinstance(body, dict) or body.get("code") != REFUSAL_PUT_FAILED:
        return None
    if "file_id" in body:
        return PutFailed(file_id=_str(body["file_id"], "file_id"))
    file_id = file_for_message(message_id) if file_for_message is not None and message_id else None
    if file_id is None:
        raise FileContractError("put_failed names no outstanding put")
    return PutFailed(file_id=file_id)


def _parse_put(p: dict[str, Any]) -> FilePut:
    return FilePut(
        file_id=_str(p.get("file_id"), "file_id"),
        path=_absolute(p.get("path"), "path"),
        sha256=_sha(p.get("sha256"), "sha256"),
    )


def _parse_deleted(p: dict[str, Any]) -> FileDeleted:
    return FileDeleted(path=_absolute(p.get("path"), "path"))


def _parse_changed(p: dict[str, Any]) -> FileChanged:
    part, parts = _chunk(p.get("part"), p.get("parts"))
    return FileChanged(
        path=_absolute(p.get("path"), "path"),
        size=_int(p.get("size"), "size", minimum=0),
        sha256=_sha(p.get("sha256"), "sha256"),
        part=part,
        parts=parts,
        data=_str(p.get("data"), "data"),
    )


def _parse_skipped(p: dict[str, Any]) -> FileSkipped:
    reason = p.get("reason")
    if reason not in SKIP_REASONS:
        raise FileContractError("reason of workspace.file.skipped is not a known reason")
    limit = p.get("limit")
    return FileSkipped(
        path=_absolute(p.get("path"), "path"),
        reason=reason,
        limit=None if limit is None else _int(limit, "limit", minimum=0),
    )


def _parse_snapshot(p: dict[str, Any]) -> WorkspaceSnapshot:
    part, parts = _chunk(p.get("part"), p.get("parts"))
    files = p.get("files")
    if not isinstance(files, list):
        raise FileContractError("files of workspace.snapshot is not a list")
    request_id = p.get("request_id")
    if request_id is not None:
        request_id = _str(request_id, "request_id")
    return WorkspaceSnapshot(files=tuple(_entry(f) for f in files), part=part, parts=parts, request_id=request_id)


_EVENT_PARSERS = {
    EVENT_PUT: _parse_put,
    EVENT_DELETED: _parse_deleted,
    EVENT_CHANGED: _parse_changed,
    EVENT_SKIPPED: _parse_skipped,
    EVENT_SNAPSHOT: _parse_snapshot,
}


# --- field checks ----------------------------------------------------------------------------------------------------


def _exact(payload: dict[str, Any], required: set[str], kind: str) -> None:
    """The adapter's required fields, and no field the vendored schema does not define for the kind."""
    allowed = set(_defined(E2_MESSAGES, kind).get("properties", {}))
    missing = required - payload.keys()
    extra = payload.keys() - allowed
    if missing or extra:
        raise FileContractError(f"payload of {kind} has the wrong fields")


def _str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise FileContractError(f"{name} is not a non-empty string")
    return value


def _int(value: Any, name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise FileContractError(f"{name} is not an integer >= {minimum}")
    return value


def _sha(value: Any, name: str) -> str:
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise FileContractError(f"{name} is not a lowercase sha256 hex digest")
    return value


def _absolute(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or "\x00" in value:
        raise FileContractError(f"{name} is not an absolute path")
    return value


def _relative(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value or value.startswith("/") or "\x00" in value:
        raise FileContractError(f"{name} is not a path relative to the workspace")
    return value


def _chunk(part: Any, parts: Any) -> tuple[int, int]:
    """A chunk's position: ``parts`` is the total (at least 1); ``part`` is at most ``parts``. The runtime does not
    say whether ``part`` counts from 0 or 1, so both are accepted."""
    total = _int(parts, "parts", minimum=1)
    position = _int(part, "part", minimum=0)
    if position > total:
        raise FileContractError("part is beyond parts")
    return position, total


def _entry(value: Any) -> SnapshotEntry:
    if not isinstance(value, dict):
        raise FileContractError("a snapshot entry is not an object")
    return SnapshotEntry(
        path=_absolute(value.get("path"), "path"),
        size=_int(value.get("size"), "size", minimum=0),
        sha256=_sha(value.get("sha256"), "sha256"),
    )
