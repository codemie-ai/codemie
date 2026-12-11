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

"""Ingest of an events answer: admission, per-event validation and event.rejected rows (spec Components 6, AC7).

The repository is a fake that records its calls; ``test_ingest_pg.py`` runs the AC7 cases on PostgreSQL.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

import pytest

from codemie.repository.codeminions_event_repository import StoreResult
from codemie.service.codeminions.channel.answers import contract_for
from codemie.service.codeminions.channel.errors import ChannelProtocolError
from codemie.service.codeminions.channel.ingest import (
    REJECT_FIELD_MAX,
    TOO_DEEP_REASON,
    admit,
    ingest,
    rejected,
    storable,
)

SID = "s-1"
GEN = 3


class FakeRepo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, list[dict]]] = []
        self.threads: list[threading.Thread] = []

    def store_events(self, session_id: str, generation: int, events: list[dict]) -> StoreResult:
        self.calls.append((session_id, generation, events))
        self.threads.append(threading.current_thread())
        return StoreResult.STORED


def event(seq: int, **overrides) -> dict:
    base = {
        "session": SID,
        "seq": seq,
        "time": "2026-11-18T00:00:00Z",
        "kind": "agent.update",
        "source": "agent",
        "payload": {"n": seq},
    }
    base.update(overrides)
    return base


def answer(events: list[dict], latest_seq: int) -> dict:
    return {"events": events, "latest_seq": latest_seq, "stream": "st-1"}


def _without_seq() -> list[dict]:
    e = event(11)
    del e["seq"]
    return [e]


BAD_SEQ_ANSWERS = {
    "missing": (10, answer(_without_seq(), 20)),
    "bool": (0, answer([event(True)], 20)),
    "float": (10, answer([event(11.0)], 20)),
    "negative": (10, answer([event(-1)], 20)),
    "zero": (-1, answer([event(0)], 20)),
    "above_bigint": (2**63 - 1, answer([event(2**63)], 2**63)),
    "gap": (10, answer([event(11), event(13)], 20)),
    "repeat": (10, answer([event(11), event(11)], 20)),
    "not_after_plus_one": (10, answer([event(12)], 20)),
    "more_than_latest": (10, answer([event(11), event(12), event(13)], 12)),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", BAD_SEQ_ANSWERS.keys())
async def test_admission_refuses_bad_seq_answers(case):
    after, body = BAD_SEQ_ANSWERS[case]
    repo = FakeRepo()

    with pytest.raises(ChannelProtocolError):
        await ingest(repo, SID, GEN, after, body, contract_for(1))

    assert repo.calls == []


@pytest.mark.asyncio
async def test_admission_refuses_more_events_than_requested():
    repo = FakeRepo()
    with pytest.raises(ChannelProtocolError, match="beyond_max_events"):
        await ingest(repo, SID, GEN, 10, answer([event(11), event(12), event(13)], 20), contract_for(1), max_events=2)

    limit = contract_for(1).limits["max_events"]
    flood = answer([event(seq) for seq in range(1, limit + 2)], limit + 1)
    with pytest.raises(ChannelProtocolError, match="beyond_max_events"):
        await ingest(repo, SID, GEN, 0, flood, contract_for(1))

    assert repo.calls == []


def test_admit_accepts_contiguous_seqs_up_to_latest():
    admit(10, answer([event(11), event(12)], 12))
    admit(10, answer([], 10))
    admit(2**63 - 2, answer([event(2**63 - 1)], 2**63 - 1))


@pytest.mark.asyncio
async def test_valid_non_setup_events_stored_as_received_off_the_loop():
    repo = FakeRepo()
    events = [event(11), event(12, kind="session.phase", payload={"phase": "work"})]

    result = await ingest(repo, SID, GEN, 10, answer(events, 12), contract_for(1))

    assert result == StoreResult.STORED
    assert repo.calls == [(SID, GEN, events)]
    assert repo.threads[0] is not threading.main_thread()


def _without_kind() -> dict:
    e = event(11)
    del e["kind"]
    return e


def _deep(depth: int = 100_000) -> list:
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


HOSTILE = {
    "kind_missing": _without_kind(),
    "wrong_session": event(11, session="s-other"),
    "source_gateway": event(11, source="gateway"),
    "gateway_kind": event(11, kind="approval.decided"),
    "bad_payload": event(11, kind="session.phase", payload={}),
    "kind_not_str": event(11, kind=7),
    "nul_value": event(11, payload={"text": "a\x00b"}),
    "nul_key": event(11, payload={"a\x00": 1}),
    "nul_in_list": event(11, payload={"items": [["x", "\x00"]]}),
    "nan": event(11, payload={"x": float("nan")}),
    "inf": event(11, payload={"x": float("inf")}),
    "lone_surrogate": event(11, payload={"x": "\ud800"}),
    "deep_payload": event(11, payload={"x": _deep()}),
    "deep_kind": event(11, kind=_deep()),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", HOSTILE.keys())
async def test_hostile_event_becomes_rejected_row_at_its_seq(case):
    repo = FakeRepo()
    contract = contract_for(1)

    await ingest(repo, SID, GEN, 10, answer([HOSTILE[case], event(12)], 12), contract)

    [(_, _, stored)] = repo.calls
    row, valid = stored
    assert valid == event(12)
    assert (row["seq"], row["kind"], row["source"], row["session"]) == (11, "event.rejected", "gateway", SID)
    assert set(row["payload"]) == {"kind", "reason", "parent_id"}
    assert row["payload"]["parent_id"] is None
    contract.validate_event(row, origin="gateway")  # the row is itself a valid gateway event
    assert storable(row)


def test_storable_walks_strings_not_dumped_text():
    assert storable(event(1, payload={"text": "a\\u0000b"}))  # the six characters, not a NUL
    assert not storable(event(1, payload={"deep": [{"k": ["\x00"]}]}))
    assert not storable(event(1, time="2026\x00"))


def test_rejected_fields_are_repr_escaped_and_truncated():
    row = rejected(SID, 5, "x\x00\ud800" + "k" * 500, "r" * 500)

    assert row["payload"]["kind"].startswith("'x\\x00\\ud800k")
    assert len(row["payload"]["kind"]) == REJECT_FIELD_MAX
    assert len(row["payload"]["reason"]) == REJECT_FIELD_MAX
    assert row["time"].endswith("Z")
    assert storable(row)


def test_rejected_handles_missing_kind():
    row = rejected(SID, 5, None, "missing kind")

    assert row["payload"]["kind"] == "None"


@pytest.mark.asyncio
async def test_rejected_reason_carries_no_host_text():
    repo = FakeRepo()
    hostile = [
        event(11, session="HOSTILE-session"),
        event(12, source="HOSTILE-source"),
        event(13, kind="HOSTILE-kind", source="HOSTILE-source"),
        event(14, time=["HOSTILE-time"]),
    ]

    await ingest(repo, SID, GEN, 10, answer(hostile, 14), contract_for(1))

    [(_, _, stored)] = repo.calls
    for row in stored:
        assert row["kind"] == "event.rejected"
        assert "HOSTILE" not in row["payload"]["reason"], row["payload"]["reason"]


@pytest.mark.asyncio
async def test_ingest_validates_against_bound_id_and_stores_under_session():
    fork = "s-fork"
    events = [event(11), event(12)]  # carry the source session id SID, as a fork's sandbox emits

    repo = FakeRepo()
    await ingest(repo, fork, GEN, 10, answer(events, 12), contract_for(1), bound_session_id=SID)
    assert repo.calls == [(fork, GEN, events)]

    unbound = FakeRepo()
    await ingest(unbound, fork, GEN, 10, answer(events, 12), contract_for(1))
    stored = unbound.calls[0][2]
    assert [row["kind"] for row in stored] == ["event.rejected", "event.rejected"]
    assert [row["session"] for row in stored] == [fork, fork]


_SETUP_FIXTURE = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "setup_log_userinfo_url.json").read_text(encoding="utf-8")
)
_USERINFO = "u:" + "tok"


async def _stored(events: list[dict]) -> list[dict]:
    repo = FakeRepo()
    await ingest(repo, SID, GEN, 10, answer(events, 10 + len(events)), contract_for(1))
    [(_, _, stored)] = repo.calls
    return stored


@pytest.mark.asyncio
@pytest.mark.parametrize("sample", _SETUP_FIXTURE["samples"], ids=lambda sample: sample["name"])
async def test_setup_fixture_samples_are_stored_without_the_credential(sample):
    events = [event(11 + i, kind=kind, payload=payload) for i, (kind, payload) in enumerate(sample["events"])]
    events.append(event(11 + len(events), kind="setup.done", payload={"result": sample["result"]}))

    stored = await _stored(events)

    assert [row["kind"] for row in stored] == [e["kind"] for e in events]
    assert all(_SETUP_FIXTURE["credential"] not in json.dumps(row) for row in stored)


@pytest.mark.asyncio
async def test_setup_log_clone_line_keeps_the_url_without_userinfo():
    clone = _SETUP_FIXTURE["samples"][0]
    events = [event(11 + i, kind=kind, payload=payload) for i, (kind, payload) in enumerate(clone["events"])]

    stored = await _stored(events)

    lines = [row["payload"]["line"] for row in stored if row["kind"] == "setup.log"]
    assert lines[0] == "$ git clone --progress -- https://127.0.0.1:9/none.git <workspace>/proj"


@pytest.mark.asyncio
async def test_setup_log_script_output_loses_the_credential():
    script = _SETUP_FIXTURE["samples"][1]
    events = [event(11 + i, kind=kind, payload=payload) for i, (kind, payload) in enumerate(script["events"])]

    stored = await _stored(events)

    assert stored[2]["payload"]["line"] == "cloning https://127.0.0.1:9/none.git"


@pytest.mark.asyncio
async def test_setup_log_shell_quoted_url_keeps_its_quotes():
    line = f"$ git clone -- 'https://{_USERINFO}@h/x.git' dir"

    [row] = await _stored([event(11, kind="setup.log", payload={"line": line})])

    assert row["payload"]["line"] == "$ git clone -- 'https://h/x.git' dir"


@pytest.mark.asyncio
async def test_setup_phase_without_state_becomes_rejected():
    [row] = await _stored([event(11, kind="setup.phase", payload={"phase": "clone", "name": "repo"})])

    assert (row["seq"], row["kind"], row["source"]) == (11, "event.rejected", "gateway")


@pytest.mark.asyncio
async def test_valid_setup_phase_with_name_and_command_is_stored_as_received():
    payload = {"phase": "clone", "name": "repo", "state": "started", "command": "git clone -- 'https://h/r.git' repo"}
    received = event(11, kind="setup.phase", payload=payload)

    [stored] = await _stored([received])

    assert stored == received


@pytest.mark.asyncio
async def test_setup_phase_command_is_redacted_and_other_payloads_unchanged():
    with_command = {"phase": "clone", "state": "started", "command": f"git clone https://{_USERINFO}@h/r.git"}
    without_command = {"phase": "clone", "state": "failed"}

    stored = await _stored(
        [
            event(11, kind="setup.phase", payload=with_command),
            event(12, kind="setup.phase", payload=without_command),
        ]
    )

    assert stored[0]["payload"] == {**with_command, "command": "git clone https://h/r.git"}
    assert stored[1]["payload"] == without_command


@pytest.mark.asyncio
async def test_setup_phase_input_url_and_marketplace_are_redacted_on_ingest():
    """``setup.phase.input`` (contract 257a937): a clone's ``url`` and a plugin's ``marketplace`` lose their userinfo,
    as ``command`` does; the other fields are stored as received."""
    clone = {
        "phase": "clone",
        "name": "repo",
        "state": "started",
        "input": {"name": "repo", "url": f"https://{_USERINFO}@h/r.git", "branch": "main"},
    }
    plugin = {
        "phase": "plugins",
        "name": "lint",
        "state": "started",
        "input": {"marketplace": f"https://{_USERINFO}@h/market.git", "plugin": "lint"},
    }

    stored = await _stored(
        [event(11, kind="setup.phase", payload=clone), event(12, kind="setup.phase", payload=plugin)]
    )

    assert [row["kind"] for row in stored] == ["setup.phase", "setup.phase"]
    assert stored[0]["payload"]["input"] == {"name": "repo", "url": "https://h/r.git", "branch": "main"}
    assert stored[1]["payload"]["input"] == {"marketplace": "https://h/market.git", "plugin": "lint"}
    assert _USERINFO not in repr(stored)


@pytest.mark.asyncio
async def test_the_new_host_kinds_are_stored_as_received():
    received = [
        event(
            11, kind="agent.start", payload={"state": "started", "mode": "new", "agent": "claude-code", "model": None}
        ),
        event(12, kind="process.started", payload={"process_id": "t1", "parent_id": "t1", "command": "npm run dev"}),
        event(13, kind="process.ended", payload={"process_id": "t1", "parent_id": "t1", "reason": "exited"}),
    ]

    assert await _stored(received) == received


@pytest.mark.asyncio
async def test_added_setup_payload_field_is_redacted():
    payload = {"line": "x", "cwd": f"https://{_USERINFO}@h/w"}

    [row] = await _stored([event(11, kind="setup.log", payload=payload)])

    assert row["payload"] == {"line": "x", "cwd": "https://h/w"}


@pytest.mark.asyncio
async def test_setup_done_result_is_redacted_and_keeps_its_prefix():
    failed = f"failed: git clone failed (128): fatal: https://{_USERINFO}@h/r.git refused"

    stored = await _stored(
        [
            event(11, kind="setup.done", payload={"result": failed}),
            event(12, kind="setup.done", payload={"result": "ok"}),
        ]
    )

    assert stored[0]["payload"]["result"] == "failed: git clone failed (128): fatal: https://h/r.git refused"
    assert stored[1]["payload"]["result"] == "ok"


@pytest.mark.asyncio
async def test_setup_log_omitted_marker_is_stored_equal():
    marker = {"line": {"omitted": "oversize", "bytes": 5000}, "phase": "clone"}

    [row] = await _stored([event(11, kind="setup.log", payload=marker)])

    assert row["payload"] == marker


@pytest.mark.asyncio
async def test_non_setup_kinds_with_a_userinfo_url_are_byte_equal():
    events = [
        event(11, payload={"n": 11, "text": f"see https://{_USERINFO}@h/r"}),
        event(12, kind="host.note", payload={"text": f"https://{_USERINFO}@h/r"}),
    ]

    stored = await _stored(events)

    assert [row["kind"] for row in stored] == ["agent.update", "host.note"]
    assert json.dumps(stored) == json.dumps(events)


@pytest.mark.asyncio
async def test_refused_setup_event_still_becomes_rejected():
    [row] = await _stored([event(11, kind="setup.done", payload={"result": 7})])

    assert row["kind"] == "event.rejected"


@pytest.mark.asyncio
async def test_setup_payload_too_deep_to_redact_becomes_rejected_and_the_batch_is_stored():
    deep_setup = event(11, kind="setup.log", payload={"line": "x", "extra": _deep(sys.getrecursionlimit())})

    row, valid = await _stored([deep_setup, event(12)])

    assert (row["seq"], row["kind"], row["payload"]["reason"]) == (11, "event.rejected", repr(TOO_DEEP_REASON))
    assert valid == event(12)
