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

"""Input hash and dirty-source warning of the local stand (EPMCDME-17754, AC6, RUN-5)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.scripts.local_stand_util import run_stand


def _component(
    root: Path, name: str, needs: str = "", inputs: str = "", external: str = "", provides: str = ""
) -> Path:
    d = root / "components" / name
    d.mkdir(parents=True, exist_ok=True)
    lines = [f'NEEDS="{needs}"', f'INPUTS="{inputs}"', f'EXTERNAL_FILES="{external}"', "KIND=host"]
    if provides:
        lines.append(f'PROVIDES="{provides}"')
    lines += ["c_apply() { :; }", "c_ready() { :; }", "c_delete() { :; }"]
    (d / "component.sh").write_text("\n".join(lines) + "\n")
    return d


def _profile(root: Path, components: list[str]) -> None:
    p = root / "profiles"
    p.mkdir(parents=True, exist_ok=True)
    (p / ("p" + ".env")).write_text(f': "${{STAND_COMPONENTS:={" ".join(components)}}}"\n')


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "f.txt").write_text("one\n")
    (path / "deploy" / "substrate").mkdir(parents=True)
    (path / "deploy" / "substrate" / "pool.yaml").write_text("pool: 1\n")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _stand(tmp_path: Path, *args: str, env: dict[str, str] | None = None):
    full = {
        "STAND_COMPONENTS_DIR": str(tmp_path / "components"),
        "STAND_PROFILES_DIR": str(tmp_path / "profiles"),
        "STAND_PROFILE": "p",
        **(env or {}),
    }
    return run_stand(list(args), tmp_path, env=full)


def _hash(tmp_path: Path, name: str, env: dict[str, str] | None = None) -> str:
    r = _stand(tmp_path, "__hash", name, env=env)
    assert r.returncode == 0, r.stderr
    out = r.stdout.strip()
    assert len(out) == 64
    return out


def test_hash_is_stable_and_changes_with_a_file_in_the_component_dir(tmp_path):
    d = _component(tmp_path, "a")
    _profile(tmp_path, ["a"])
    first = _hash(tmp_path, "a")
    assert _hash(tmp_path, "a") == first
    (d / "manifest.yaml").write_text("x: 1\n")
    second = _hash(tmp_path, "a")
    assert second != first
    (d / "manifest.yaml").write_text("x: 2\n")
    assert _hash(tmp_path, "a") != second


def test_hash_changes_with_an_inputs_value(tmp_path):
    _component(tmp_path, "a", inputs="FOO")
    _profile(tmp_path, ["a"])
    assert _hash(tmp_path, "a", {"FOO": "1"}) == _hash(tmp_path, "a", {"FOO": "1"})
    assert _hash(tmp_path, "a", {"FOO": "1"}) != _hash(tmp_path, "a", {"FOO": "2"})


def test_git_ref_input_resolves_to_its_commit(tmp_path):
    repo = _repo(tmp_path / "backend")
    _component(tmp_path, "a", inputs="BACKEND_SRC BACKEND_REF")
    _profile(tmp_path, ["a"])
    env = {"BACKEND_SRC": str(repo), "BACKEND_REF": "main"}
    first = _hash(tmp_path, "a", env)
    (repo / "f.txt").write_text("two\n")
    _git(repo, "commit", "-q", "-am", "second")
    assert _hash(tmp_path, "a", env) != first


def test_two_names_of_one_commit_hash_equal(tmp_path):
    repo = _repo(tmp_path / "backend")
    _git(repo, "branch", "alias")
    _component(tmp_path, "a", inputs="BACKEND_SRC BACKEND_REF")
    _profile(tmp_path, ["a"])
    assert _hash(tmp_path, "a", {"BACKEND_SRC": str(repo), "BACKEND_REF": "main"}) == _hash(
        tmp_path, "a", {"BACKEND_SRC": str(repo), "BACKEND_REF": "alias"}
    )


def test_unknown_ref_fails_naming_it(tmp_path):
    repo = _repo(tmp_path / "backend")
    _component(tmp_path, "a", inputs="BACKEND_SRC BACKEND_REF")
    _profile(tmp_path, ["a"])
    r = _stand(tmp_path, "__hash", "a", env={"BACKEND_SRC": str(repo), "BACKEND_REF": "nope"})
    assert r.returncode != 0
    assert "BACKEND_REF" in r.stderr and "nope" in r.stderr


def test_external_substrate_file_enters_the_hash(tmp_path):
    repo = _repo(tmp_path / "runtime")
    _component(tmp_path, "a", external="${RUNTIME_SRC}/deploy/substrate/*")
    _profile(tmp_path, ["a"])
    env = {"RUNTIME_SRC": str(repo)}
    first = _hash(tmp_path, "a", env)
    (repo / "deploy" / "substrate" / "pool.yaml").write_text("pool: 2\n")
    assert _hash(tmp_path, "a", env) != first


def test_changed_backend_env_file_with_spaces_changes_input_hash(tmp_path):
    _component(tmp_path, "backend", external=r"\${BACKEND_ENV_FILE}")
    _profile(tmp_path, ["backend"])
    dotenv = tmp_path / "backend config"
    dotenv.write_text("LITE_LLM_APP_KEY=first-fixture-value\n")
    env = {"BACKEND_ENV_FILE": str(dotenv)}
    before = _hash(tmp_path, "backend", env)
    dotenv.write_text("LITE_LLM_APP_KEY=second-fixture-value\n")
    assert _hash(tmp_path, "backend", env) != before


def test_external_glob_matching_nothing_fails(tmp_path):
    _component(tmp_path, "a", external="${RUNTIME_SRC}/deploy/substrate/*")
    _profile(tmp_path, ["a"])
    (tmp_path / "rt").mkdir()
    r = _stand(tmp_path, "__hash", "a", env={"RUNTIME_SRC": str(tmp_path / "rt")})
    assert r.returncode != 0
    assert "matches no file" in r.stderr


def test_dependency_change_changes_dependants_hash_not_the_reverse(tmp_path):
    base = _component(tmp_path, "base")
    app = _component(tmp_path, "app", needs="base")
    _profile(tmp_path, ["base", "app"])
    app_before, base_before = _hash(tmp_path, "app"), _hash(tmp_path, "base")
    (base / "extra").write_text("x")
    assert _hash(tmp_path, "app") != app_before
    assert _hash(tmp_path, "base") != base_before
    base_now = _hash(tmp_path, "base")
    (app / "extra").write_text("y")
    assert _hash(tmp_path, "base") == base_now


def test_needs_through_a_role_is_followed(tmp_path):
    prov = _component(tmp_path, "stub", provides="llm")
    _component(tmp_path, "app", needs="llm")
    _profile(tmp_path, ["stub", "app"])
    before = _hash(tmp_path, "app")
    (prov / "extra").write_text("x")
    assert _hash(tmp_path, "app") != before


def test_unrelated_things_leave_the_hash_equal(tmp_path):
    _component(tmp_path, "a", inputs="FOO")
    _component(tmp_path, "b")
    _profile(tmp_path, ["a", "b"])
    first = _hash(tmp_path, "a", {"FOO": "1"})
    (tmp_path / "components" / "b" / "extra").write_text("x")
    assert _hash(tmp_path, "a", {"FOO": "1", "OTHER": "z"}) == first


def test_dirty_tree_warns_without_changing_the_hash(tmp_path):
    repo = _repo(tmp_path / "runtime")
    _component(tmp_path, "a", inputs="RUNTIME_SRC RUNTIME_REF")
    _profile(tmp_path, ["a"])
    # BACKEND_SRC defaults to this repository, whose tree may be dirty: point it at a directory outside any checkout
    env = {"RUNTIME_SRC": str(repo), "RUNTIME_REF": "main", "BACKEND_SRC": str(tmp_path / "no-backend")}
    clean = _stand(tmp_path, "__warn_dirty", env=env)
    assert clean.returncode == 0
    assert "uncommitted" not in clean.stderr
    before = _hash(tmp_path, "a", env)
    (repo / "f.txt").write_text("dirty\n")
    dirty = _stand(tmp_path, "__warn_dirty", env=env)
    assert dirty.returncode == 0
    assert f"uncommitted changes in {repo} are deployed as they are on disk" in dirty.stderr
    assert _hash(tmp_path, "a", env) == before


def test_dirty_backend_tree_also_warns(tmp_path):
    repo = _repo(tmp_path / "backend")
    _component(tmp_path, "a")
    _profile(tmp_path, ["a"])
    (repo / "f.txt").write_text("dirty\n")
    r = _stand(tmp_path, "__warn_dirty", env={"BACKEND_SRC": str(repo)})
    assert f"uncommitted changes in {repo} are not deployed" in r.stderr


def test_stored_hash_roundtrip_and_unchanged(tmp_path):
    _component(tmp_path, "a", inputs="FOO")
    _profile(tmp_path, ["a"])
    assert _stand(tmp_path, "__hash_unchanged", "a", env={"FOO": "1"}).returncode != 0
    assert _stand(tmp_path, "__store_hash", "a", env={"FOO": "1"}).returncode == 0
    stored = (tmp_path / "home" / ".codemie-local-stand" / "hashes" / "a").read_text().strip()
    assert stored == _hash(tmp_path, "a", {"FOO": "1"})
    assert _stand(tmp_path, "__hash_unchanged", "a", env={"FOO": "1"}).returncode == 0
    assert _stand(tmp_path, "__hash_unchanged", "a", env={"FOO": "2"}).returncode != 0


def _synced(tmp_path: Path, sub: str) -> dict[str, str]:
    """Component a ships RUNTIME_SRC/<sub> as it is on disk (SYNC_SOURCES); returns its environment."""
    repo = _repo(tmp_path / "runtime")
    d = _component(tmp_path, "a", inputs="RUNTIME_SRC RUNTIME_REF")
    with (d / "component.sh").open("a") as f:
        f.write(f'SYNC_SOURCES="RUNTIME_SRC:{sub}"\n')
    _profile(tmp_path, ["a"])
    return {"RUNTIME_SRC": str(repo), "RUNTIME_REF": "main"}


def test_the_working_tree_of_a_synced_source_enters_the_hash(tmp_path):
    env = _synced(tmp_path, ".")
    repo = Path(env["RUNTIME_SRC"])
    clean = _hash(tmp_path, "a", env)
    (repo / "f.txt").write_text("edited\n")
    edited = _hash(tmp_path, "a", env)
    assert edited != clean, "an uncommitted edit is shipped, so it is an input"
    (repo / "new.txt").write_text("untracked\n")
    untracked = _hash(tmp_path, "a", env)
    assert untracked != edited, "an untracked file is shipped too"
    (repo / "new.txt").write_text("untracked, changed\n")
    assert _hash(tmp_path, "a", env) != untracked
    (repo / "new.txt").unlink()
    (repo / "f.txt").write_text("one\n")
    assert _hash(tmp_path, "a", env) == clean


def test_only_the_synced_subdirectory_of_a_source_enters_the_hash(tmp_path):
    env = _synced(tmp_path, "deploy/substrate")
    repo = Path(env["RUNTIME_SRC"])
    clean = _hash(tmp_path, "a", env)
    (repo / "f.txt").write_text("edited outside\n")
    assert _hash(tmp_path, "a", env) == clean
    (repo / "deploy" / "substrate" / "pool.yaml").write_text("pool: 9\n")
    assert _hash(tmp_path, "a", env) != clean
