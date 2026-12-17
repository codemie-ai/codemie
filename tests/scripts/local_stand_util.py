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

"""Helpers for the local-stand script tests: run `stand` with stub binaries and a tmp HOME (EPMCDME-17754)."""

from __future__ import annotations

import os
import socket
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
STAND_DIR = REPO_ROOT / "scripts" / "local-stand"
STAND = STAND_DIR / "codeminion-stand"


@dataclass
class StandResult:
    returncode: int
    stdout: str
    stderr: str
    home: Path
    stand_home: Path
    bin_dir: Path

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


def stub_bin(bin_dir: Path, name: str, exit_code: int = 0, stdout: str = "", stderr: str = "") -> Path:
    """Create an executable `name` in bin_dir that appends its argv (one line) to `<bin_dir>/<name>.calls`."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / name
    calls = bin_dir / f"{name}.calls"
    out = bin_dir / f"{name}.stdout"
    err = bin_dir / f"{name}.stderr"
    out.write_text(stdout)
    err.write_text(stderr)
    path.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{calls}"\n'
        f'cat "{out}"\n'
        f'cat "{err}" >&2\n'
        f"exit {exit_code}\n"
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def stub_calls(bin_dir: Path, name: str) -> list[str]:
    """Argument lines a stub created by stub_bin recorded, in call order."""
    calls = bin_dir / f"{name}.calls"
    return calls.read_text().splitlines() if calls.exists() else []


def free_port() -> int:
    """A TCP port nothing on this host listens on now, so a test never collides with a running stand's ports."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def run_stand(
    args: list[str],
    tmp_path: Path,
    env: dict[str, str] | None = None,
    stubs: dict[str, dict] | None = None,
    stdin: str | None = None,
    timeout: int = 60,
) -> StandResult:
    """Run `stand <args>` with HOME and STAND_HOME under tmp_path and stub executables first on PATH.

    stubs maps an executable name to stub_bin keyword arguments (exit_code, stdout, stderr).
    """
    home = tmp_path / "home"
    stand_home = home / ".codemie-local-stand"
    bin_dir = tmp_path / "stubs"
    home.mkdir(parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, kwargs in (stubs or {}).items():
        stub_bin(bin_dir, name, **kwargs)
    full_env = {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(home),
        "LANG": "C",
    }
    full_env.update(env or {})
    proc = subprocess.run(
        ["bash", str(STAND), *args],
        env=full_env,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return StandResult(proc.returncode, proc.stdout, proc.stderr, home, stand_home, bin_dir)
