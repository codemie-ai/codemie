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

"""The vendored CodeMinions contract must match its PIN and be reproducible by the sync script."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[4] / "src" / "codemie" / "clients" / "codeminions_contract"
SYNC = Path(__file__).resolve().parents[4] / "scripts" / "codeminions_contract_sync.py"
UNPINNED = {"__init__.py", "PIN"}


def _vendored(root: Path) -> dict[str, Path]:
    return {
        p.relative_to(root).as_posix(): p
        for p in root.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and p.relative_to(root).as_posix() not in UNPINNED
    }


def _pin_entries() -> tuple[str, dict[str, str]]:
    lines = (PKG / "PIN").read_text().splitlines()
    entries = {}
    for line in lines[1:]:
        digest, rel = line.split("  ", 1)
        entries[rel] = digest
    return lines[0], entries


def test_vendored_files_match_pin() -> None:
    first, entries = _pin_entries()
    files = _vendored(PKG)

    assert first.startswith("commit ")
    assert set(files) == set(entries)
    for rel, path in files.items():
        assert hashlib.sha256(path.read_bytes()).hexdigest() == entries[rel], rel


def test_sync_reproduces_vendored_files(tmp_path: Path) -> None:
    dest = tmp_path / "out"

    subprocess.run([sys.executable, str(SYNC), str(PKG), str(dest)], check=True, capture_output=True)

    assert (dest / "PIN").read_bytes() == (PKG / "PIN").read_bytes()
    original, synced = _vendored(PKG), _vendored(dest)
    assert set(original) == set(synced)
    for rel, path in original.items():
        assert synced[rel].read_bytes() == path.read_bytes(), rel


def test_vendored_contract_loads_version_one() -> None:
    from codemie.clients.codeminions_contract import contract

    assert contract.load(1).version == 1


def _sync(src: Path, dest: Path) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SYNC), str(src), str(dest)], capture_output=True, text=True)


def test_resync_refuses_files_edited_since_pin(tmp_path: Path) -> None:
    src = tmp_path / "src"
    shutil.copytree(PKG, src, ignore=shutil.ignore_patterns("__pycache__"))
    (src / "index.json").write_bytes((src / "index.json").read_bytes() + b"\n")

    result = _sync(src, tmp_path / "out")

    assert result.returncode != 0
    assert "index.json" in result.stderr
    assert not (tmp_path / "out" / "PIN").exists()


def test_resync_refuses_empty_pin(tmp_path: Path) -> None:
    src = tmp_path / "src"
    shutil.copytree(PKG, src, ignore=shutil.ignore_patterns("__pycache__"))
    (src / "PIN").write_text("")

    result = _sync(src, tmp_path / "out")

    assert result.returncode != 0
    assert "IndexError" not in result.stderr
    assert "PIN" in result.stderr


def test_sync_refuses_dirty_runtime_checkout(tmp_path: Path) -> None:
    src = tmp_path / "runtime"
    shutil.copytree(PKG, src, ignore=shutil.ignore_patterns("__pycache__", "PIN"))
    git = ["git", "-C", str(src), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "c"], check=True)
    (src / "contract.py").write_bytes((src / "contract.py").read_bytes() + b"# edit\n")

    result = _sync(src, tmp_path / "out")

    assert result.returncode != 0
    assert "uncommitted" in result.stderr
    subprocess.run([*git, "checkout", "-q", "--", "contract.py"], check=True)
    assert _sync(src, tmp_path / "out").returncode == 0


SAMPLES = Path(__file__).resolve().parent / "samples"


def test_pin_names_the_runtime_commit_and_the_events_schema_digest() -> None:
    """The commit and the e3 digest are read from ``PIN``, so a re-pin changes no constant here."""
    first, entries = _pin_entries()
    e3 = "schemas/v1/e3-events.schema.json"

    assert re.fullmatch(r"commit [0-9a-f]{40}", first)
    assert entries[e3] == hashlib.sha256((PKG / e3).read_bytes()).hexdigest()


def test_recorded_turn_end_with_input_message_id_validates() -> None:
    import json

    from codemie.clients.codeminions_contract import contract

    payload = json.loads((SAMPLES / "agent_turn_end.json").read_text())

    assert payload["input_message_id"]
    assert '"input_message_id"' in (PKG / "schemas/v1/e3-events.schema.json").read_text()
    contract.load(1).check_event_payload("agent.turn_end", payload)


@pytest.mark.parametrize("sample", ["agent_state.json", "agent_state_oversize.json"])
def test_recorded_agent_state_validates_against_a_schema_that_defines_it(sample: str) -> None:
    import json

    from codemie.clients.codeminions_contract import contract

    payload = json.loads((SAMPLES / sample).read_text())

    assert payload["open_question_ids"]
    assert '"agent.state"' in (PKG / "schemas/v1/e3-events.schema.json").read_text()
    contract.load(1).check_event_payload("agent.state", payload)


RUNTIME_COMMIT = (
    "aa81094a08d50cb97ac8b9298be142df2f60f23c"  # the runtime HEAD whose reset text names reset_epoch and reset_id
)
WORKSPACE_EVENTS = {
    "workspace.file.put",
    "workspace.file.deleted",
    "workspace.file.changed",
    "workspace.file.skipped",
    "workspace.snapshot",
}


def _e3_defs() -> dict:
    return json.loads((PKG / "schemas/v1/e3-events.schema.json").read_text())["$defs"]


def test_pin_names_the_workspace_contract_commit() -> None:
    first, _ = _pin_entries()

    assert first == f"commit {RUNTIME_COMMIT}"


def test_vendored_events_schema_defines_the_workspace_event_kinds() -> None:
    assert WORKSPACE_EVENTS.issubset(_e3_defs())


def test_vendored_events_schema_lists_symlink_among_the_skipped_reasons() -> None:
    reason = _e3_defs()["workspace.file.skipped"]["properties"]["reason"]["description"]

    assert '"symlink"' in reason


def test_vendored_message_refused_documents_put_failed() -> None:
    refused = _e3_defs()["message.refused"]["properties"]["error"]["properties"]["code"]["description"]

    assert "put_failed" in refused


def test_vendored_messages_schema_defines_the_file_messages() -> None:
    from codemie.clients.codeminions_contract import contract

    defined = set(contract.load(1).kinds("e2-messages.schema.json"))

    assert {"session.workspace.put", "session.workspace.delete", "session.workspace.snapshot"} <= defined


def test_vendored_hello_schema_documents_the_file_part() -> None:
    hello = json.loads((PKG / "schemas/v1/e2-hello.schema.json").read_text())
    parts = hello["$defs"]["answer"]["properties"]["parts"]["description"]

    assert "documented values text and file" in parts


def test_vendored_index_publishes_the_workspace_limits_the_adapter_uses() -> None:
    from codemie.service.codeminions.channel import files_contract as fc

    host_limits = json.loads((PKG / "index.json").read_text())["host"]["limits"]
    pinned = {
        "put_max_bytes": host_limits["workspace_put_max_bytes"],
        "sync_max_bytes": host_limits["workspace_sync_max_bytes"],
        "max_files": host_limits["workspace_max_files"],
        "max_incomplete_puts": host_limits["workspace_staging_max_files"],
        "staging_max_bytes": host_limits["workspace_staging_max_bytes"],
        "sync_budget_events": host_limits["workspace_turn_budget_events"],
        "sync_budget_bytes": host_limits["workspace_turn_budget_bytes"],
    }

    assert pinned == {name: getattr(fc.LIMITS, name) for name in pinned}


def _props(name: str, kind: str) -> dict:
    return json.loads((PKG / f"schemas/v1/{name}").read_text())["$defs"][kind]["properties"]


@pytest.mark.parametrize(
    ("kind", "fields"),
    [
        ("session.reset.done", {"reset_id", "reset_epoch"}),
        ("agent.start", {"input_message_id"}),
        ("workspace.snapshot", {"request_id"}),
    ],
)
def test_vendored_events_schema_carries_the_explicit_correlation_fields(kind: str, fields: set[str]) -> None:
    assert fields <= set(_props("e3-events.schema.json", kind))


def test_vendored_hello_schema_carries_reset_epoch_and_agent_session() -> None:
    hello = json.loads((PKG / "schemas/v1/e2-hello.schema.json").read_text())

    assert json.dumps(hello).count('"reset_epoch"') >= 1
    assert '"agent_session"' in json.dumps(hello)


def test_vendored_error_event_documents_a_cause() -> None:
    assert '"cause"' in (PKG / "schemas/v1/e3-events.schema.json").read_text()


def test_vendored_session_reset_text_names_reset_epoch() -> None:
    reset = json.loads((PKG / "schemas/v1/e2-messages.schema.json").read_text())["$defs"]["session.reset"]
    done = _e3_defs()["session.reset.done"]

    assert "reset_epoch" in reset["description"]
    assert "reset_id" in done["description"]
    assert "reset_epoch" in done["description"]
