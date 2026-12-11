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

"""``redacted_setup_payload``: the read-time redaction of a stored setup.* payload."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from codemie.service.codeminions_chat.chat_projection import PageContext, project_page
from codemie.service.codeminions.sessions import user_kinds
from codemie.service.codeminions.sessions.user_kinds import VISIBLE_KINDS, redacted_setup_payload
from codemie.service.codeminions_chat.user_sessions import user_event

FIXTURE = json.loads((Path(__file__).parent.parent / "fixtures" / "setup_log_userinfo_url.json").read_text())
CREDENTIAL = FIXTURE["credential"]
RAW_EVENTS = [(kind, payload) for sample in FIXTURE["samples"] for kind, payload in sample["events"]]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_setup_phase_is_visible():
    assert "setup.phase" in VISIBLE_KINDS


@pytest.mark.parametrize(("kind", "payload"), RAW_EVENTS)
def test_no_credential_survives_and_redaction_is_idempotent(kind, payload):
    redacted = redacted_setup_payload(kind, payload)

    assert not any(CREDENTIAL in text for text in _strings(redacted))
    assert redacted_setup_payload(kind, redacted) == redacted


def test_the_raw_fixture_does_hold_the_credential():
    assert any(CREDENTIAL in text for _, payload in RAW_EVENTS for text in _strings(payload))


def test_the_input_payload_is_not_mutated():
    kind, payload = next(event for event in RAW_EVENTS if CREDENTIAL in json.dumps(event[1]))
    before = json.dumps(payload)

    redacted_setup_payload(kind, payload)

    assert json.dumps(payload) == before


def test_a_redaction_failure_shows_nothing(monkeypatch):
    def fail(_value):
        raise RecursionError

    monkeypatch.setattr(user_kinds, "redact_values", fail)

    assert redacted_setup_payload("setup.log", {"line": "x"}) == {}


def test_a_non_setup_payload_passes_untouched():
    payload = {"url": "https://u:" + CREDENTIAL + "@h/x.git"}

    assert redacted_setup_payload("gateway.decision", payload) is payload


TOKEN = "glpat-" + "x" * 20


def test_redacted_preview_masks_a_raw_token_and_gives_none_when_too_deep(monkeypatch):
    preview = {"method": "POST", "body": f'{{"t": "{TOKEN}"}}', "body_bytes": 30}

    assert user_kinds.redacted_preview(preview) == {"method": "POST", "body": '{"t": "***"}', "body_bytes": 30}

    def fail(_value):
        raise RecursionError

    monkeypatch.setattr(user_kinds, "redact_values", fail)
    assert user_kinds.redacted_preview(preview) is None


def test_user_payload_masks_the_decision_preview_and_keeps_the_setup_masking():
    decision = {"decision": "allow", "url": "https://h/x", "request": {"method": "POST", "body": TOKEN}}

    shown = user_kinds.user_payload("gateway.decision", decision)

    assert shown == {"decision": "allow", "url": "https://h/x", "request": {"method": "POST", "body": "***"}}
    assert decision["request"]["body"] == TOKEN
    assert user_kinds.user_payload("setup.log", {"line": f"token {TOKEN}"}) == {"line": "token ***"}
    other = {"text": TOKEN}
    assert user_kinds.user_payload("agent.update", other) is other


def test_user_payload_drops_a_preview_too_deep_to_mask(monkeypatch):
    monkeypatch.setattr(user_kinds, "redacted_preview", lambda preview: None)

    assert user_kinds.user_payload("gateway.decision", {"decision": "allow", "request": {"body": "x"}}) == {
        "decision": "allow"
    }


def test_admin_payload_drops_the_preview_of_a_gateway_decision_only():
    decision = {"decision": "allow", "request": {"method": "POST"}}
    other = {"request": {"method": "POST"}}

    assert user_kinds.admin_payload("gateway.decision", decision) == {"decision": "allow"}
    assert "request" in decision
    assert user_kinds.admin_payload("approval.requested", other) is other


def _raw_rows(sample: dict) -> list[SimpleNamespace]:
    """The sample's raw stored rows, a credential-bearing name and its raw setup.done result appended (AC8)."""
    events = [*sample["events"], ["setup.done", {"result": f"failed: see https://u:{CREDENTIAL}@h/x.git"}]]
    events.insert(
        0, ["setup.phase", {"phase": "plugins", "name": f"https://u:{CREDENTIAL}@h/p.git", "state": "started"}]
    )
    return [
        SimpleNamespace(ordinal=index, time="2026-11-25T00:00:00Z", kind=kind, source="host", payload=payload)
        for index, (kind, payload) in enumerate(events, start=1)
    ]


@pytest.mark.parametrize("sample", FIXTURE["samples"], ids=lambda sample: sample["name"])
def test_no_credential_of_a_raw_stored_row_reaches_a_frame(sample):
    rows = _raw_rows(sample)
    assert any(CREDENTIAL in json.dumps(row.payload) for row in rows)

    frames = [frame for page in project_page([user_event(row) for row in rows], PageContext()) for frame in page or []]

    assert frames
    assert not any(CREDENTIAL in frame.model_dump_json() for frame in frames)
