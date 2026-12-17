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

"""up / down / status / logs / info orchestration and --print of the local stand (EPMCDME-17754, AC5, AC7, AC17).

The platform is a fake (`STAND_PLATFORM_FILE`): it records verbs in a log file outside STAND_HOME and runs
`platform_exec` scripts with the local bash, so cluster components run here too.
"""

from __future__ import annotations

import os
import pty
import subprocess
import time
from pathlib import Path

from tests.scripts.local_stand_util import STAND, free_port, run_stand

FAKE_PLATFORM = r"""
_rec() {
  if [[ "${STAND_PRINT:-0}" == 1 ]]; then printf '+ fake %s\n' "$*"; else printf '%s\n' "$*" >>"$FAKE_LOG"; fi
}
platform_doctor() { _rec doctor; }
platform_up() { _rec up; }
platform_status() { printf '%s\n' "${FAKE_STATUS:-ready}"; }
platform_down() { _rec down; }
platform_exec() {
  local script
  script=$(cat)
  printf 'exec\n' >>"$FAKE_LOG"
  STAND_STATE_DIR="$FAKE_STATE" bash -c "$script"
}
platform_sync() { mkdir -p "$FAKE_STATE/src"; rm -rf "$FAKE_STATE/src/$2"; cp -R "$1" "$FAKE_STATE/src/$2"; }
platform_fetch() { _rec fetch "$@"; }
platform_forward() { _rec forward "$@"; }
platform_stop_forwards() { _rec stop_forwards; }
"""


def _component(root: Path, name: str, kind: str = "cluster", needs: str = "", destructive: bool = False) -> Path:
    d = root / "components" / name
    d.mkdir(parents=True, exist_ok=True)
    lines = [
        f'NEEDS="{needs}"',
        f"KIND={kind}",
        'INPUTS=""',
        f"DESTRUCTIVE_APPLY={1 if destructive else 0}",
        f'c_apply() {{ printf "applied {name}\\n" >>"$FAKE_LOG"; touch "$FAKE_STATE/ready-{name}"; }}',
        f'c_ready() {{ test -f "$FAKE_STATE/ready-{name}"; }}',
        f'c_delete() {{ printf "deleted {name}\\n" >>"$FAKE_LOG"; rm -f "$FAKE_STATE/ready-{name}"; }}',
        f'c_logs() {{ printf "ns-{name} deploy/{name}\\n"; }}',
    ]
    (d / "component.sh").write_text("\n".join(lines) + "\n")
    return d


def _fixture(tmp_path: Path) -> dict[str, str]:
    root = tmp_path / "fix"
    _component(root, "a")
    _component(root, "b", needs="a", destructive=True)
    _component(root, "backend", needs="b")
    _component(root, "ui", kind="host", needs="backend")
    _component(root, "old")  # on disk, not in the profile: orphaned
    (root / "profiles").mkdir(parents=True)
    # profile order differs from NEEDS order on purpose
    (root / "profiles" / "p.env").write_text(': "${STAND_COMPONENTS:=ui backend b a}"\n')
    (root / "platforms").mkdir()
    (root / "platforms" / "fake.sh").write_text(FAKE_PLATFORM)
    state = tmp_path / "vmstate"
    state.mkdir()
    # what the real `doctor` that `up` runs needs to pass (it has its own tests): sources and an enterprise wheel
    (tmp_path / "src-runtime").mkdir()
    (tmp_path / "src-ui").mkdir()
    wheel = tmp_path / "enterprise.whl"
    wheel.write_text("w")
    dotenv = tmp_path / "dotenv-of-the-backend"
    dotenv.write_text("SUPERADMIN_EMAIL=admin@dummy.example\nSUPERADMIN_PASSWORD=DUMMY-password-1234\n")
    return {
        "BACKEND_ENV_FILE": str(dotenv),
        "RUNTIME_SRC": str(tmp_path / "src-runtime"),
        "UI_SRC": str(tmp_path / "src-ui"),
        "BACKEND_SRC": str(Path(__file__).resolve().parents[2]),
        "BACKEND_REF": "HEAD",
        "CODEMIE_ENTERPRISE_WHEEL": str(wheel),
        "STAND_COMPONENTS_DIR": str(root / "components"),
        "STAND_PROFILES_DIR": str(root / "profiles"),
        "STAND_PROFILE": "p",
        "STAND_PLATFORM_FILE": str(root / "platforms" / "fake.sh"),
        "FAKE_LOG": str(tmp_path / "fake.log"),
        "FAKE_STATE": str(state),
        # free ports: doctor checks the real host ports, and a running stand holds the defaults
        "BACKEND_PORT": str(free_port()),
        "UI_PORT": str(free_port()),
        "STAND_READY_INTERVAL": "0",
    }


def _log(tmp_path: Path) -> list[str]:
    f = tmp_path / "fake.log"
    return f.read_text().splitlines() if f.exists() else []


def _applied(tmp_path: Path) -> list[str]:
    return [line.split(" ", 1)[1] for line in _log(tmp_path) if line.startswith("applied ")]


_FIXTURES: dict[str, dict[str, str]] = {}


def _setup(tmp_path: Path) -> dict[str, str]:
    """Write the fixture components, profile and fake platform; return the environment that selects them."""
    env = _fixture(tmp_path)
    _FIXTURES[str(tmp_path)] = env
    return env


def _stand(tmp_path: Path, *args: str, env: dict[str, str] | None = None, stdin: str | None = "", stubs=None):
    full = {**_FIXTURES[str(tmp_path)], **(env or {})}
    return run_stand(list(args), tmp_path, env=full, stdin=stdin, stubs=stubs)


def _port(tmp_path: Path, which: str) -> str:
    return _FIXTURES[str(tmp_path)][f"{which}_PORT"]


def _bare_path(tmp_path: Path) -> str:
    """A PATH with the system basics only: no limactl, kubectl, kind or docker."""
    return f"{tmp_path / 'stubs'}{os.pathsep}/usr/bin{os.pathsep}/bin"


def _index(lines: list[str], text: str) -> int:
    for i, line in enumerate(lines):
        if text in line:
            return i
    raise AssertionError(f"{text!r} not in output:\n" + "\n".join(lines))


# --- --print (AC5) ---------------------------------------------------------------------------------------------


def test_print_up_lists_platform_then_components_in_needs_order_and_changes_nothing(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "--print", "up", env={"PATH": _bare_path(tmp_path)})
    assert r.returncode == 0, r.output
    out = r.stdout.splitlines()
    order = [_index(out, t) for t in ("would run doctor", "+ fake up", "would apply a", "would apply b")]
    order += [_index(out, "would apply backend"), _index(out, "would apply ui")]
    assert order == sorted(order)
    assert "would apply old" not in r.stdout
    assert not r.stand_home.exists(), "--print must not create the stand home"
    assert _log(tmp_path) == []


def test_print_up_needs_no_runtime_or_ui_source(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "--print", "up", env={"PATH": _bare_path(tmp_path), "RUNTIME_SRC": "", "UI_SRC": ""})
    assert r.returncode == 0, r.output


def test_print_down_lists_forwards_then_platform_and_changes_nothing(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "--print", "down", env={"PATH": _bare_path(tmp_path)})
    assert r.returncode == 0, r.output
    out = r.stdout.splitlines()
    assert _index(out, "+ fake stop_forwards") < _index(out, "+ fake down")
    assert not r.stand_home.exists()
    assert _log(tmp_path) == []


def test_print_down_with_names_deletes_in_reverse_order(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "--print", "down", "a", "backend", env={"PATH": _bare_path(tmp_path)})
    assert r.returncode == 0, r.output
    out = r.stdout.splitlines()
    assert _index(out, "would delete backend") < _index(out, "would delete a")
    assert "would delete b" not in out
    assert not r.stand_home.exists()


# --- up --------------------------------------------------------------------------------------------------------


def test_up_applies_in_order_records_hashes_and_forwards_the_backend(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "up")
    assert r.returncode == 0, r.output
    assert _applied(tmp_path) == ["a", "b", "backend", "ui"]
    log = _log(tmp_path)
    assert log.index("up") < len(log) - 1
    fwd = [line for line in log if line.startswith("forward ")]
    assert len(fwd) == 1 and fwd[0].endswith(f" {_port(tmp_path, 'BACKEND')}")
    # the forward starts after the backend is applied and before the host component
    assert log.index("applied backend") < log.index(fwd[0]) < log.index("applied ui")
    for c in ("a", "b", "backend", "ui"):
        assert (r.stand_home / "hashes" / c).is_file()
    assert f"http://127.0.0.1:{_port(tmp_path, 'UI')}" in r.stdout
    # the login is the superadmin of the backend dotenv file: its path is named, no file of ours holds a login
    assert "SUPERADMIN_EMAIL" in r.stdout and str(tmp_path / "dotenv-of-the-backend") in r.stdout
    assert "DUMMY-password-1234" not in r.stdout + r.stderr
    assert not (r.stand_home / "credentials").exists()
    assert not (r.stand_home / "lock").exists()


def test_up_skips_ready_components_with_an_unchanged_hash(tmp_path):
    _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    r = _stand(tmp_path, "up")
    assert r.returncode == 0, r.output
    assert _applied(tmp_path) == ["a", "b", "backend", "ui"], "the second up applies nothing"


def test_up_reapplies_a_component_that_is_not_ready(tmp_path):
    env = _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    (Path(env["FAKE_STATE"]) / "ready-a").unlink()
    r = _stand(tmp_path, "up")
    assert r.returncode == 0, r.output
    assert _applied(tmp_path)[4:] == ["a"]


def test_up_fails_with_the_error_format_when_ready_never_passes(tmp_path):
    env = _setup(tmp_path)
    comp = Path(env["STAND_COMPONENTS_DIR"]) / "a" / "component.sh"
    comp.write_text(comp.read_text() + "c_ready() { false; }\nREADY_TIMEOUT=1\n")
    r = _stand(tmp_path, "up")
    assert r.returncode != 0
    assert 'error: a: step "ready" failed' in r.stderr
    assert "continue with: codeminion-stand up a" in r.stderr
    assert "b" not in _applied(tmp_path)


def test_up_stops_at_a_failing_apply_without_storing_its_hash(tmp_path):
    env = _setup(tmp_path)
    comp = Path(env["STAND_COMPONENTS_DIR"]) / "a" / "component.sh"
    comp.write_text(comp.read_text() + 'c_apply() { printf "applied a\\n" >>"$FAKE_LOG"; return 1; }\n')
    r = _stand(tmp_path, "up")
    assert r.returncode != 0
    assert 'error: a: step "apply" failed' in r.stderr
    assert "continue with: codeminion-stand up a" in r.stderr
    assert 'step "ready"' not in r.stderr, "a failed apply stops at once, not after the ready wait"
    assert not (tmp_path / "home" / ".codemie-local-stand" / "hashes" / "a").exists()
    assert _applied(tmp_path) == ["a"], "no dependant is applied"


def test_up_of_a_host_component_alone_starts_the_forward_of_a_ready_backend(tmp_path):
    _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    before = len(_log(tmp_path))
    r = _stand(tmp_path, "up", "ui")
    assert r.returncode == 0, r.output
    fwd = [line for line in _log(tmp_path)[before:] if line.startswith("forward ")]
    assert len(fwd) == 1 and fwd[0].endswith(f" {_port(tmp_path, 'BACKEND')}"), _log(tmp_path)[before:]


def test_up_of_a_host_component_without_a_ready_backend_starts_no_forward(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "up", "ui")
    assert r.returncode == 0, r.output
    assert not [line for line in _log(tmp_path) if line.startswith("forward ")]


def test_up_rejects_an_unknown_component(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "up", "nope")
    assert r.returncode != 0
    assert "nope" in r.stderr


def test_lock_message_names_the_stand_vm(tmp_path):
    _setup(tmp_path)
    lock = tmp_path / "home" / ".codemie-local-stand" / "lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{os.getpid()}\n")
    r = _stand(tmp_path, "up", env={"STAND_VM": "my-vm"})
    assert r.returncode != 0
    assert "stand busy: my-vm" in r.stderr


# --- DESTRUCTIVE_APPLY (AC7) -----------------------------------------------------------------------------------


def _change_b(env: dict[str, str]) -> None:
    comp = Path(env["STAND_COMPONENTS_DIR"]) / "b" / "component.sh"
    comp.write_text(comp.read_text() + "# changed\n")


def _assert_stopped_before_b(tmp_path: Path, r) -> None:
    assert r.returncode != 0
    assert "re-run with STAND_YES=1 or codeminion-stand up b" in r.stderr
    assert _applied(tmp_path) == ["a", "b", "backend", "ui"], "neither b nor its dependants are re-applied"


def test_destructive_reapply_stops_on_non_tty_stdin(tmp_path):
    env = _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    _change_b(env)
    r = _stand(tmp_path, "up", stdin="y\n")
    _assert_stopped_before_b(tmp_path, r)
    assert "Re-apply now?" not in r.stderr, "no prompt without a terminal"


def test_destructive_reapply_stops_when_the_answer_is_no(tmp_path):
    env = _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    _change_b(env)
    full = {
        "PATH": f"{tmp_path / 'stubs'}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path / "home"),
        "LANG": "C",
        **env,
    }
    master, slave = pty.openpty()
    try:
        os.write(master, b"n\n")
        proc = subprocess.run(
            ["bash", str(STAND), "up"],
            env=full,
            stdin=slave,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    finally:
        os.close(slave)
        os.close(master)
    assert "Re-apply now? [y/N]" in proc.stderr, "the prompt is shown on a terminal"
    assert proc.returncode != 0
    assert "re-run with STAND_YES=1 or codeminion-stand up b" in proc.stderr
    assert _applied(tmp_path) == ["a", "b", "backend", "ui"]


def test_destructive_reapply_runs_with_stand_yes(tmp_path):
    env = _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    _change_b(env)
    r = _stand(tmp_path, "up", env={"STAND_YES": "1"})
    assert r.returncode == 0, r.output
    assert _applied(tmp_path)[4:] == ["b", "backend", "ui"]


def test_naming_the_destructive_component_is_consent(tmp_path):
    env = _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    _change_b(env)
    r = _stand(tmp_path, "up", "b")
    assert r.returncode == 0, r.output
    assert _applied(tmp_path)[4:] == ["b"]


# --- status (AC17) ---------------------------------------------------------------------------------------------


def test_status_before_up_shows_absent_components(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "status", env={"FAKE_STATUS": "absent"})
    assert r.returncode == 0, r.output
    assert "platform: absent" in r.stdout
    for c in ("a", "b", "backend", "ui"):
        assert f"component {c}: absent" in r.stdout
    assert "component old: orphaned" in r.stdout
    assert "capability networkpolicy: not probed" in r.stdout
    assert "forwards: none" in r.stdout
    assert not r.stand_home.exists(), "status writes nothing"


def test_status_after_up_reports_every_state_and_the_recorded_probe(tmp_path):
    env = _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    home = tmp_path / "home" / ".codemie-local-stand"
    (home / "capabilities").write_text(
        f"networkpolicy pass {int(time.time()) - 7200} allowed reached, refused blocked\n"
    )
    (home / "pids").mkdir(exist_ok=True)
    (home / "pids" / "forward-28080.pid").write_text(f"{os.getpid()}\n")
    (Path(env["FAKE_STATE"]) / "ready-a").unlink()
    comp = Path(env["STAND_COMPONENTS_DIR"]) / "ui" / "component.sh"
    comp.write_text(comp.read_text() + "# changed\n")
    before = _log(tmp_path)
    r = _stand(tmp_path, "status")
    assert r.returncode == 0, r.output
    assert "platform: ready" in r.stdout
    assert "capability networkpolicy: pass (2h ago)" in r.stdout
    assert "component a: not ready" in r.stdout
    assert "component backend: ready" in r.stdout
    assert "component ui: changed" in r.stdout
    assert "component old: orphaned" in r.stdout
    forwards = [line for line in r.stdout.splitlines() if line.startswith("forwards: ")]
    assert forwards == [f"forwards: 127.0.0.1:28080 (pid {os.getpid()})"], forwards  # each forward once
    after = _log(tmp_path)[len(before) :]
    assert set(after) <= {"exec"}, f"status only probes c_ready, it never runs platform verbs: {after}"


# --- logs ------------------------------------------------------------------------------------------------------


def test_logs_of_a_host_component_reads_its_log_file(tmp_path):
    _setup(tmp_path)
    logs = tmp_path / "home" / ".codemie-local-stand" / "logs"
    logs.mkdir(parents=True)
    (logs / "ui.log").write_text("vite ready\n")
    r = _stand(tmp_path, "logs", "ui")
    assert r.returncode == 0, r.output
    assert "vite ready" in r.stdout


def test_logs_of_a_cluster_component_runs_kubectl_logs_for_its_workloads(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "logs", "backend", stubs={"kubectl": {"stdout": "backend log line\n"}})
    assert r.returncode == 0, r.output
    assert "backend log line" in r.stdout
    calls = (tmp_path / "stubs" / "kubectl.calls").read_text()
    assert "logs -n ns-backend deploy/backend" in calls


def test_logs_needs_a_known_component(tmp_path):
    _setup(tmp_path)
    r = _stand(tmp_path, "logs", "nope")
    assert r.returncode != 0
    assert "nope" in r.stderr


# --- info ------------------------------------------------------------------------------------------------------


def _git_repo(path: Path) -> str:
    path.mkdir(parents=True)
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "t"],
        ["config", "user.email", "t@example.com"],
        ["config", "commit.gpgsign", "false"],
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True)
    (path / "f.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "i"], check=True)
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()


def test_info_prints_urls_the_login_source_and_resolved_sources(tmp_path):
    _setup(tmp_path)
    repo = tmp_path / "backend-src"
    commit = _git_repo(repo)
    (repo / "dirty.txt").write_text("d\n")
    r = _stand(tmp_path, "info", env={"BACKEND_SRC": str(repo), "BACKEND_REF": "main"})
    assert r.returncode == 0, r.output
    assert f"http://127.0.0.1:{_port(tmp_path, 'UI')}" in r.stdout
    assert f"http://127.0.0.1:{_port(tmp_path, 'BACKEND')}" in r.stdout
    assert "SUPERADMIN_EMAIL" in r.stdout and str(tmp_path / "dotenv-of-the-backend") in r.stdout
    assert "credentials" not in r.stdout
    assert commit in r.stdout
    assert "uncommitted changes" in r.stderr


# --- down ------------------------------------------------------------------------------------------------------


def test_down_stops_host_processes_then_forwards_then_platform(tmp_path):
    _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    sleeper = subprocess.Popen(["sleep", "60"])
    try:
        pids = tmp_path / "home" / ".codemie-local-stand" / "pids"
        pids.mkdir(exist_ok=True)
        (pids / "ui.pid").write_text(f"{sleeper.pid}\n")
        r = _stand(tmp_path, "down", env={"STAND_YES": "1"})
        assert r.returncode == 0, r.output
        assert sleeper.wait(timeout=10) is not None
    finally:
        if sleeper.poll() is None:
            sleeper.kill()
    log = _log(tmp_path)
    assert log.index("stop_forwards") < log.index("down")
    assert not (tmp_path / "home" / ".codemie-local-stand" / "hashes").exists()


def test_down_with_names_deletes_them_in_reverse_order(tmp_path):
    _setup(tmp_path)
    assert _stand(tmp_path, "up").returncode == 0
    r = _stand(tmp_path, "down", "a", "backend")
    assert r.returncode == 0, r.output
    deleted = [line for line in _log(tmp_path) if line.startswith("deleted ")]
    assert deleted == ["deleted backend", "deleted a"]
    hashes = tmp_path / "home" / ".codemie-local-stand" / "hashes"
    assert not (hashes / "a").exists() and (hashes / "b").exists()
