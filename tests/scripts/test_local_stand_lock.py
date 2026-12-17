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

"""Per-stand exclusive lock of the local stand: live holder, dead holder, takeover race, release (EPMCDME-17754, AC8)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from tests.scripts.local_stand_util import run_stand


def _lock_dir(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".codemie-local-stand" / "lock"


def _write_lock(tmp_path: Path, pid: str | None) -> Path:
    d = _lock_dir(tmp_path)
    d.mkdir(parents=True)
    if pid is not None:
        (d / "pid").write_text(pid + "\n")
    return d


def _dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def test_live_holder_makes_stand_busy(tmp_path):
    _write_lock(tmp_path, str(os.getpid()))
    r = run_stand(["__lock_take", "true"], tmp_path)
    assert r.returncode != 0
    assert "stand busy" in r.stderr
    assert "locked by pid" in r.stderr
    assert _lock_dir(tmp_path).is_dir(), "a live holder's lock must stay"


def test_dead_holder_is_taken_over(tmp_path):
    _write_lock(tmp_path, str(_dead_pid()))
    r = run_stand(["__lock_take", "true"], tmp_path)
    assert r.returncode == 0, r.stderr
    assert not _lock_dir(tmp_path).exists(), "the lock is released when the command exits"


def test_empty_pid_file_younger_than_a_minute_is_busy(tmp_path):
    _write_lock(tmp_path, None)
    r = run_stand(["__lock_take", "true"], tmp_path)
    assert r.returncode != 0
    assert "stand busy" in r.stderr
    assert "being taken by another process" in r.stderr
    assert _lock_dir(tmp_path).is_dir()


def test_empty_pid_file_older_than_a_minute_is_taken_over(tmp_path):
    d = _write_lock(tmp_path, None)
    old = d.stat().st_mtime - 120
    os.utime(d, (old, old))
    r = run_stand(["__lock_take", "true"], tmp_path)
    assert r.returncode == 0, r.stderr


def test_takeover_race_fails_when_another_process_wins(tmp_path):
    _write_lock(tmp_path, str(_dead_pid()))
    # test-only seam: runs between removing the stale lock and re-creating it; the "other process" takes it here
    hook = f'mkdir "{_lock_dir(tmp_path)}"'
    r = run_stand(["__lock_take", "true"], tmp_path, env={"STAND_LOCK_TAKEOVER_HOOK": hook})
    assert r.returncode != 0
    assert "lock taken during takeover" in r.stderr


def test_release_removes_only_our_own_lock(tmp_path):
    d = _write_lock(tmp_path, str(os.getpid()))
    r = run_stand(["__lock_release"], tmp_path)
    assert r.returncode == 0, r.stderr
    assert d.is_dir(), "release must not remove a lock held by another pid"


def test_release_removes_lock_held_by_this_process(tmp_path):
    # while the command runs, the stand process holds the lock: its pid file is present; after exit it is gone
    probe = 'test -f "$HOME/.codemie-local-stand/lock/pid" && echo held >&2'
    r = run_stand(["__lock_take", "bash", "-c", probe], tmp_path)
    assert r.returncode == 0, r.stderr
    assert "held" in r.stderr
    assert not _lock_dir(tmp_path).exists()
