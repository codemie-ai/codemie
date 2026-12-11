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

"""Vendor the CodeMinions runtime contract: `codeminions_contract_sync.py <src> <dest>`.

Copies `contract.py`, `index.json` and the `schemas/` tree from <src> into <dest> and writes `PIN`: a `commit <sha>`
line, then one sorted `<sha256>  <relpath>` line per vendored file. The commit comes from <src>/PIN when present (a
re-sync from an already vendored folder, refused when any file no longer matches its pinned hash), otherwise from
`git -C <src> rev-parse HEAD` (the runtime checkout, refused when it has uncommitted changes under <src>).
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

TOP_LEVEL_FILES = ("contract.py", "index.json")
SCHEMAS_DIR = "schemas"
_ARGC = 3  # script name, <src>, <dest>


def _git(src: Path, *args: str) -> str:
    git = shutil.which("git")
    if git is None:
        raise SystemExit("git not found")
    return subprocess.run(  # noqa: S603  # fixed argv, src is an operator-supplied path
        [git, "-C", str(src), *args], check=True, capture_output=True, text=True
    ).stdout


def _pinned_commit(pin: Path, files: dict[str, bytes]) -> str:
    """The commit line of an existing PIN, after checking every file still has the hash the PIN records."""
    lines = pin.read_text().splitlines()
    if not lines or not lines[0].startswith("commit "):
        raise SystemExit(f"{pin}: first line must be 'commit <sha>'")
    pinned = {rel: digest for digest, rel in (line.split("  ", 1) for line in lines[1:] if "  " in line)}
    actual = {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()}
    differing = sorted(rel for rel in pinned.keys() | actual.keys() if pinned.get(rel) != actual.get(rel))
    if differing:
        raise SystemExit(f"{pin}: files differ from their pinned hashes: {', '.join(differing)}")
    return lines[0]


def _commit(src: Path, files: dict[str, bytes]) -> str:
    pin = src / "PIN"
    if pin.is_file():
        return _pinned_commit(pin, files)
    if _git(src, "status", "--porcelain", "--", ".").strip():
        raise SystemExit(f"{src}: the checkout has uncommitted changes; commit or discard them before pinning")
    return f"commit {_git(src, 'rev-parse', 'HEAD').strip()}"


def _contract_files(src: Path) -> dict[str, bytes]:
    files = {name: (src / name).read_bytes() for name in TOP_LEVEL_FILES}
    for path in sorted((src / SCHEMAS_DIR).rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            files[path.relative_to(src).as_posix()] = path.read_bytes()
    return files


def sync(src: Path, dest: Path) -> None:
    files = _contract_files(src)
    commit = _commit(src, files)
    shutil.rmtree(dest / SCHEMAS_DIR, ignore_errors=True)
    for rel, data in files.items():
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    lines = [commit] + [f"{hashlib.sha256(files[rel]).hexdigest()}  {rel}" for rel in sorted(files)]
    (dest / "PIN").write_text("\n".join(lines) + "\n")


def main(argv: list[str]) -> int:
    if len(argv) != _ARGC:
        sys.stderr.write("usage: codeminions_contract_sync.py <src> <dest>\n")
        return 2
    sync(Path(argv[1]), Path(argv[2]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
