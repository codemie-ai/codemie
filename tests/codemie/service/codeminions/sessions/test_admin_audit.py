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

from __future__ import annotations

from unittest.mock import patch

from codemie.service.codeminions.sessions.admin_audit import emit_codeminions_admin_audit


def test_emit_codeminions_admin_audit_logs_allowed_event():
    with patch("codemie.service.codeminions.sessions.admin_audit.logger") as mock_logger:
        record = emit_codeminions_admin_audit(
            actor_user_id="user-1",
            action="session.stop",
            target_type="session",
            target_id="sess-123",
            project="proj-a",
            outcome="allowed",
            reason="operator requested stop",
        )

    assert record["actor_user_id"] == "user-1"
    assert record["action"] == "session.stop"
    assert record["target_type"] == "session"
    assert record["target_id"] == "sess-123"
    assert record["project"] == "proj-a"
    assert record["outcome"] == "allowed"
    assert record["reason"] == "operator requested stop"
    mock_logger.info.assert_called_once()
    msg = mock_logger.info.call_args.args[0]
    assert "codeminions_admin_audit" in msg
    assert "actor_user_id=user-1" in msg
    assert "action=session.stop" in msg
    assert "outcome=allowed" in msg


def test_emit_codeminions_admin_audit_escapes_newlines_and_control_chars():
    with patch("codemie.service.codeminions.sessions.admin_audit.logger") as mock_logger:
        record = emit_codeminions_admin_audit(
            actor_user_id="user-1\nforged=true",
            action="session.revoke",
            target_type="session",
            target_id="sess-1\r\nfake",
            project="proj\ta",
            outcome="denied",
            reason="line1\nline2\rline3\x00end",
        )

    assert "\n" not in record["reason"]
    assert "\r" not in record["reason"]
    assert "\\n" in record["reason"]
    assert "\\r" in record["reason"]
    assert "\\x00" in record["reason"]
    mock_logger.warning.assert_called_once()
    msg = mock_logger.warning.call_args.args[0]
    assert "\n" not in msg
    assert "\r" not in msg


def test_emit_codeminions_admin_audit_never_logs_sensitive_fields():
    with patch("codemie.service.codeminions.sessions.admin_audit.logger") as mock_logger:
        record = emit_codeminions_admin_audit(
            actor_user_id="user-1",
            action="session.inspect",
            target_type="session",
            target_id="sess-9",
            project="proj-a",
            outcome="allowed",
            details={
                "task": "secret user task",
                "prompt": "secret prompt",
                "credentials": "ghp_supersecret",
                "configuration": {"api_key": "sk-123"},
                "token": "bearer-xyz",
                "safe_count": 3,
            },
        )

    msg = mock_logger.info.call_args.args[0]
    for forbidden in ("secret user task", "secret prompt", "ghp_supersecret", "sk-123", "bearer-xyz"):
        assert forbidden not in msg
    for forbidden_key in ("task", "prompt", "credentials", "configuration", "token"):
        assert forbidden_key not in record.get("details", {})
    assert record["details"]["safe_count"] == 3
