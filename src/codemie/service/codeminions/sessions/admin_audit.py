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

"""Sanitized audit emitter for CodeMinions admin actions and access denials."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from codemie.configs.logger import logger

_FORBIDDEN_DETAIL_KEYS = frozenset(
    {
        "task",
        "prompt",
        "configuration",
        "credentials",
        "password",
        "secret",
        "token",
        "api_key",
        "authorization",
        "auth_token",
        "client_access_token",
    }
)
_DENY_OUTCOMES = frozenset({"denied", "error", "failed"})
_MAX_FIELD_LEN = 512


def _escape_log_text(value: str) -> str:
    """Escape CR/LF/TAB and control characters so untrusted text cannot forge log lines."""
    out: list[str] = []
    for ch in value[:_MAX_FIELD_LEN]:
        if ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(ch)
    return "".join(out)


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return _escape_log_text(value)
    if isinstance(value, Mapping):
        return _sanitize_details(value)
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    return value


def _sanitize_details(details: Mapping[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for key, val in details.items():
        key_str = str(key)
        if key_str.casefold() in _FORBIDDEN_DETAIL_KEYS:
            continue
        sanitized[_escape_log_text(key_str)] = _sanitize_value(val)
    return sanitized


def emit_codeminions_admin_audit(  # noqa: PLR0913
    *,
    actor_user_id: str,
    actor_email: str | None = None,
    actor_display_name: str | None = None,
    action: str,
    target_type: str,
    target_id: str | None = None,
    project: str | None = None,
    outcome: str,
    reason: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit a single-line, newline-escaped audit log for a CodeMinions admin action.

    Never logs ``task``, ``prompt``, credentials, or ``configuration``.
    """
    record: dict[str, Any] = {
        "actor_user_id": _escape_log_text(actor_user_id),
        "actor_email": _escape_log_text(actor_email) if actor_email is not None else None,
        "actor_display_name": _escape_log_text(actor_display_name) if actor_display_name is not None else None,
        "action": _escape_log_text(action),
        "target_type": _escape_log_text(target_type),
        "target_id": _escape_log_text(target_id) if target_id is not None else None,
        "project": _escape_log_text(project) if project is not None else None,
        "outcome": _escape_log_text(outcome),
        "reason": _escape_log_text(reason) if reason is not None else None,
    }
    if details is not None:
        record["details"] = _sanitize_details(details)

    parts = [
        "codeminions_admin_audit",
        f"actor_user_id={record['actor_user_id']}",
    ]
    if record["actor_email"] is not None:
        parts.append(f"actor_email={record['actor_email']}")
    if record["actor_display_name"] is not None:
        parts.append(f"actor_display_name={record['actor_display_name']}")
    parts.extend(
        [
            f"action={record['action']}",
            f"target_type={record['target_type']}",
            f"target_id={record['target_id'] if record['target_id'] is not None else '-'}",
            f"project={record['project'] if record['project'] is not None else '-'}",
            f"outcome={record['outcome']}",
        ]
    )
    if record["reason"] is not None:
        parts.append(f"reason={record['reason']}")
    if "details" in record and record["details"]:
        parts.append(f"details={json.dumps(record['details'], sort_keys=True, default=str)}")

    message = " ".join(parts)
    if outcome.casefold() in _DENY_OUTCOMES:
        logger.warning(message)
    else:
        logger.info(message)
    return record
