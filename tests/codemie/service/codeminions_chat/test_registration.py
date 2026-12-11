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

"""The bridge's single wiring point registers the CodeMinion kind once, from the main app and not the gateway."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import fields
from pathlib import Path
from unittest.mock import patch

import codemie.rest_api.main as main_module
from codemie.rest_api.models.assistant import AssistantType
from codemie.service.codeminions_chat import registration
from codemie.service.external_agent import kinds

_HOOKS = ("normalize", "request_check", "requirement_error", "check_settings", "setting_ids", "export_fields")
_SRC = Path(main_module.__file__).resolve().parent


def test_register_twice_leaves_one_codeminion_kind_with_every_hook():
    with patch.dict(kinds._KINDS):
        kinds._KINDS.clear()
        registration.register()
        registration.register()

        assert list(kinds._KINDS) == [AssistantType.CODEMINION.value]
        kind = kinds._KINDS[AssistantType.CODEMINION.value]

    assert {f.name for f in fields(kind)} >= set(_HOOKS)
    assert all(getattr(kind, hook) is not None for hook in _HOOKS)
    assert kind.config_field == "codeminion"
    assert kind.reason == "codeminion_use_session_api"
    assert kind.publish_refusal == "codeminion_not_publishable"
    assert kind.runs_on == frozenset()


# Imports the main app in a fresh interpreter that never loads tests/conftest.py, so only main.py's own call can
# register the bridge there. The optional native packages are stubbed the way tests/conftest.py stubs them.
_MAIN_IMPORT_PROBE = """
import sys
from unittest.mock import MagicMock

for name in ("tree_sitter_languages", "python_calamine", "switchyard", "switchyard.libsy", "clickhouse_connect"):
    try:
        __import__(name)
    except ImportError:
        sys.modules[name] = MagicMock()

from codemie.service.external_agent import kinds
from codemie.service.codeminions import wiring as core_wiring
from codemie.service import conversation_hooks

assert "codeminion" not in kinds._KINDS, "registered before main was imported"

import codemie.rest_api.main  # noqa: F401
from codemie.service.codeminions_chat import wiring as chat_wiring
from codemie.service.codeminions_chat.assistant_kind import CODEMINION_KIND

assert kinds._KINDS.get("codeminion") is CODEMINION_KIND, "kind"
assert core_wiring._chat_stops_factory is chat_wiring.chat_stops_for, "chat_stops slot"
assert core_wiring._history_repairs_factory is chat_wiring.history_repairs_for, "history_repairs slot"
assert chat_wiring.stop_sessions_of_deleted_chats in conversation_hooks._handlers, "delete hook"
from codemie.service.codeminions.sessions import reconcile_channel, session_inserted
from codemie.service.codeminions_chat import turn_claim

assert session_inserted._session_inserted is turn_claim.claim_after_insert, "session inserted slot"
assert reconcile_channel._notice_gate is turn_claim.notice_gate, "notice gate slot"
from codemie.service.conversation import turn_senders
from codemie.service.codeminions_chat.turn_sender import MinionTurnSender

assert isinstance(turn_senders._SENDERS.get("codeminion"), MinionTurnSender), "turn sender"
print("REGISTERED")
"""


def test_importing_the_main_app_alone_registers_the_bridge():
    result = subprocess.run(  # noqa: S603 - fixed probe run by the current interpreter
        [sys.executable, "-c", _MAIN_IMPORT_PROBE],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-3000:]
    assert "REGISTERED" in result.stdout


def test_the_gateway_app_does_not_reference_the_bridge():
    assert "codeminions_chat" not in (_SRC / "integration_gateway_app.py").read_text()


def test_register_twice_registers_the_delete_hook_once():
    from codemie.service import conversation_hooks  # noqa: PLC0415
    from codemie.service.codeminions_chat import wiring as chat_wiring  # noqa: PLC0415

    with patch.object(conversation_hooks, "_handlers", []):
        registration.register()
        registration.register()

        assert conversation_hooks._handlers == [
            chat_wiring.stop_sessions_of_deleted_chats,
        ]
