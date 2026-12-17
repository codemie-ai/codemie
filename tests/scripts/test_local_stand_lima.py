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

"""The Lima platform adapter of the local stand (EPMCDME-17754, AC10, AC13).

Never runs a real limactl, kind, kubectl or docker: `limactl` is a stub that records its argv and, only when the
test asks for it (LIMA_STUB_EXEC=1), runs the script it receives on stdin with the local bash.
"""

from __future__ import annotations

import contextlib
import os
import re
import signal
import stat
import subprocess
import time
from pathlib import Path

import pytest

from tests.scripts.local_stand_util import STAND_DIR, run_stand

VM = "codemie-local-stand"
PLATFORMS = STAND_DIR / "platforms"

LIMACTL_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$(dirname "$0")/limactl.calls"
case "$1" in
  list) [ -f "${LIMA_LIST_OUT:-/nonexistent}" ] && cat "$LIMA_LIST_OUT"; exit 0 ;;
  shell)
    if [ "${LIMA_STUB_EXEC:-0}" = 1 ]; then
      shift 2
      if [ "$1" = bash ] && [ "$2" = -s ]; then exec bash -s; fi
      exec "$@"
    fi
    cat >/dev/null
    exit 0 ;;
esac
exit 0
"""


def _profile_env(tmp_path: Path) -> dict[str, str]:
    """A profile without components, so `up`/`down` exercise only the platform."""
    profiles = tmp_path / "profiles"
    profiles.mkdir(exist_ok=True)
    (profiles / "empty.env").write_text(': "${STAND_COMPONENTS:=}"\n')
    return {"STAND_PROFILES_DIR": str(profiles), "STAND_PROFILE": "empty"}


def _stand(tmp_path: Path, *args: str, env: dict[str, str] | None = None, stdin: str | None = ""):
    bin_dir = tmp_path / "stubs"
    bin_dir.mkdir(parents=True, exist_ok=True)
    limactl = bin_dir / "limactl"
    limactl.write_text(LIMACTL_STUB)
    limactl.chmod(0o755)
    stubs = {name: {"exit_code": 0} for name in ("kubectl", "kind", "docker")}
    return run_stand(list(args), tmp_path, env={**_profile_env(tmp_path), **(env or {})}, stubs=stubs, stdin=stdin)


def _limactl_calls(tmp_path: Path) -> list[str]:
    f = tmp_path / "stubs" / "limactl.calls"
    return f.read_text().splitlines() if f.exists() else []


# --- lima.yaml port forwarding (AC10) ----------------------------------------------------------------------------


def _port_forwards(text: str) -> list[dict[str, str]]:
    """The entries of the top-level `portForwards:` list as flat key/value maps (pyyaml is not a dependency)."""
    lines = text.splitlines()
    start = lines.index("portForwards:")
    entries: list[dict[str, str]] = []
    for line in lines[start + 1 :]:
        if line and not line.startswith(" "):
            break
        m = re.match(r"\s*(- )?(\w+):\s*(.*)$", line)
        if not m:
            continue
        if m.group(1):
            entries.append({})
        entries[-1][m.group(2)] = m.group(3).strip().strip('"')
    return entries


def test_lima_yaml_keeps_vz_nested_virtualisation_and_no_mounts():
    text = (PLATFORMS / "lima.yaml").read_text()
    assert re.search(r"^vmType: vz$", text, re.M)
    assert re.search(r"^nestedVirtualization: true$", text, re.M)
    assert re.search(r"^mounts: \[\]$", text, re.M)


def test_lima_yaml_forwards_only_backend_port_to_localhost_then_ignores_everything(tmp_path):
    r = _stand(tmp_path, "__render", str(PLATFORMS / "lima.yaml"), env={"BACKEND_PORT": "28080"})
    assert r.returncode == 0, r.output
    forwards = _port_forwards(r.stdout)
    assert len(forwards) == 2, forwards
    first, last = forwards
    assert first["guestPort"] == "28080" and first["hostPort"] == "28080"
    assert first["hostIP"] == "127.0.0.1" and first["guestIP"] == "127.0.0.1"
    assert "ignore" not in first
    assert last["ignore"] == "true"
    assert last["guestPortRange"].replace(" ", "") == "[1,65535]"
    assert last["guestIP"] == "0.0.0.0"
    # the template form names the port, it is not hard-coded
    assert "${BACKEND_PORT}" in (PLATFORMS / "lima.yaml").read_text()
    assert "18080" not in r.stdout


# --- only this VM -----------------------------------------------------------------------------------------------


def test_print_up_names_only_the_stand_vm_and_runs_nothing(tmp_path):
    r = _stand(tmp_path, "--print", "up")
    assert r.returncode == 0, r.output
    printed = [line for line in r.stdout.splitlines() if line.startswith("+ limactl")]
    assert any(line.startswith(f"+ limactl create --name={VM} ") for line in printed), r.stdout
    assert any(line.startswith("+ limactl start ") and line.endswith(VM) for line in printed), r.stdout
    for line in printed:
        assert VM in line, line
        assert " stop" not in line and " delete" not in line, line
    for call in _limactl_calls(tmp_path):
        assert VM in call.split(), call
        assert not call.startswith(("stop", "delete")), call
    assert not (r.stand_home / "capabilities").exists()


def test_print_down_deletes_only_the_stand_vm(tmp_path):
    r = _stand(tmp_path, "--print", "down")
    assert r.returncode == 0, r.output
    printed = [line for line in r.stdout.splitlines() if line.startswith("+ limactl")]
    assert f"+ limactl delete --force {VM}" in printed, r.stdout
    for line in printed:
        assert VM in line, line
    assert _limactl_calls(tmp_path) == []


def test_down_asks_without_stand_yes_and_deletes_only_the_stand_vm_with_it(tmp_path):
    listing = tmp_path / "list.out"
    listing.write_text("Running\n")
    r = _stand(tmp_path, "down", env={"LIMA_LIST_OUT": str(listing)})
    assert r.returncode != 0
    assert "STAND_YES=1" in r.stderr
    assert not any(c.startswith("delete") for c in _limactl_calls(tmp_path))

    r = _stand(tmp_path, "down", env={"LIMA_LIST_OUT": str(listing), "STAND_YES": "1"})
    assert r.returncode == 0, r.output
    calls = _limactl_calls(tmp_path)
    assert f"delete --force {VM}" in calls
    for call in calls:
        assert VM in call.split(), call


# --- status reads only ------------------------------------------------------------------------------------------


def _status(tmp_path: Path, listing: str | None) -> str:
    env = {}
    if listing is not None:
        f = tmp_path / "list.out"
        f.write_text(listing)
        env["LIMA_LIST_OUT"] = str(f)
    r = _stand(tmp_path, "__platform", "platform_status", env=env)
    assert r.returncode == 0, r.output
    return r.stdout.strip()


def test_status_absent_and_stopped_never_start_anything(tmp_path):
    assert _status(tmp_path, None) == "absent"
    assert _status(tmp_path, "Stopped\n") == "stopped"
    assert _status(tmp_path, "Broken\n").startswith("broken: ")
    for call in _limactl_calls(tmp_path):
        assert call.split()[0] == "list" and VM in call.split(), call


def test_status_ready_when_the_cluster_answers(tmp_path):
    f = tmp_path / "list.out"
    f.write_text("Running\n")
    r = _stand(tmp_path, "__platform", "platform_status", env={"LIMA_LIST_OUT": str(f), "LIMA_STUB_EXEC": "1"})
    assert r.returncode == 0, r.output
    assert r.stdout.strip() == "ready"
    kubectl = (tmp_path / "stubs" / "kubectl.calls").read_text()
    assert "port-forward" not in kubectl and "apply" not in kubectl and "create" not in kubectl


# --- exec seam --------------------------------------------------------------------------------------------------


def test_platform_exec_exports_the_contract_environment(tmp_path):
    state = tmp_path / "vm-state"
    script = (
        'printf "KUBECONFIG=%s\\n" "$KUBECONFIG"\n'
        'printf "STAND_STATE_DIR=%s\\n" "$STAND_STATE_DIR"\n'
        'printf "REGISTRY=%s\\n" "$REGISTRY"\n'
        'printf "CLUSTER_ARCH=%s\\n" "$CLUSTER_ARCH"\n'
        'printf "%s\\n" "$SUBSTRATE_INSTALL_ENV" | sed "s/^/SIE /"\n'
    )
    r = _stand(
        tmp_path,
        "__platform",
        "platform_exec",
        env={"LIMA_STUB_EXEC": "1", "STAND_STATE_DIR": str(state)},
        stdin=script,
    )
    assert r.returncode == 0, r.output
    out = dict(line.split("=", 1) for line in r.stdout.splitlines() if not line.startswith("SIE "))
    assert out["KUBECONFIG"] == f"{state}/kubeconfig"
    assert out["STAND_STATE_DIR"] == str(state)
    assert out["REGISTRY"] == "localhost:5001"
    assert out["CLUSTER_ARCH"] == "arm64"
    sie = [line[4:] for line in r.stdout.splitlines() if line.startswith("SIE ")]
    assert "ATE_INSTALL_KIND=true" in sie
    assert f"KIND_CLUSTER_NAME={VM}" in sie
    assert "KO_DOCKER_REPO=localhost:5001" in sie
    assert _limactl_calls(tmp_path) == [f"shell {VM} bash -s"]


def test_no_platform_file_touches_the_user_kubeconfig():
    for path in PLATFORMS.rglob("*"):
        if path.is_file():
            text = path.read_text()
            assert ".kube/config" not in text, path
            assert "~/.kube" not in text and "$HOME/.kube" not in text, path


# --- sync -------------------------------------------------------------------------------------------------------


def test_platform_sync_puts_the_directory_content_under_src(tmp_path):
    state = tmp_path / "vm-state"
    src = tmp_path / "comp"
    (src / "manifests").mkdir(parents=True)
    (src / "component.sh").write_text("NEEDS=\n")
    (src / "manifests" / "a.yaml").write_text("kind: x\n")
    env = {"LIMA_STUB_EXEC": "1", "STAND_STATE_DIR": str(state)}
    (state / "src" / "component-x").mkdir(parents=True)
    (state / "src" / "component-x" / "stale").write_text("old")
    r = _stand(tmp_path, "__platform", "platform_sync", str(src), "component-x", env=env)
    assert r.returncode == 0, r.output
    dst = state / "src" / "component-x"
    assert (dst / "component.sh").read_text() == "NEEDS=\n"
    assert (dst / "manifests" / "a.yaml").read_text() == "kind: x\n"
    assert not (dst / "stale").exists()
    for call in _limactl_calls(tmp_path):
        assert call.split()[:2] == ["shell", VM], call


# --- fetch ------------------------------------------------------------------------------------------------------


def test_platform_fetch_writes_0600_without_echoing(tmp_path):
    state = tmp_path / "vm-state"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets" / "login").write_text("user=u\npassword=s3cret-value\n")
    dest = tmp_path / "host" / "credentials"
    r = _stand(
        tmp_path,
        "__platform",
        "platform_fetch",
        "secrets/login",
        str(dest),
        env={"LIMA_STUB_EXEC": "1", "STAND_STATE_DIR": str(state)},
    )
    assert r.returncode == 0, r.output
    assert dest.read_text() == "user=u\npassword=s3cret-value\n"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert "s3cret-value" not in r.output
    for call in _limactl_calls(tmp_path):
        assert "s3cret" not in call


# --- capabilities record ----------------------------------------------------------------------------------------


def test_capabilities_are_recorded_with_time_and_replace_older_lines(tmp_path):
    r = _stand(
        tmp_path,
        "__platform",
        "_lima_record",
        stdin="kubernetes ok v1.35.0\nnetworkpolicy ok enforced\n",
    )
    assert r.returncode == 0, r.output
    r = _stand(tmp_path, "__platform", "_lima_record", stdin="kubernetes fail v1.30.0 below 1.34\n")
    assert r.returncode == 0, r.output
    lines = (r.stand_home / "capabilities").read_text().splitlines()
    by_name = {line.split()[0]: line.split() for line in lines}
    assert set(by_name) == {"kubernetes", "networkpolicy"}
    assert by_name["kubernetes"][1] == "fail" and by_name["kubernetes"][3:] == ["v1.30.0", "below", "1.34"]
    assert by_name["networkpolicy"][1] == "ok"
    assert abs(int(by_name["kubernetes"][2]) - time.time()) < 60


# --- forward ----------------------------------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a process that died but was not reaped (a container without an init) still answers signal 0
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        try:
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
            ).stdout.strip()[:1]
        except OSError:
            return True
    return state != "Z"


def _wait_gone(pid: int, seconds: float = 10) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def test_forward_is_supervised_with_a_pid_file_and_stopped(tmp_path):
    f = tmp_path / "list.out"
    f.write_text("Running\n")
    env = {"LIMA_LIST_OUT": str(f)}
    r = _stand(tmp_path, "__platform", "platform_forward", "codemie", "codemie", "8080", "28080", env=env)
    assert r.returncode == 0, r.output
    pidf = r.stand_home / "pids" / "forward-28080.pid"
    pid = int(pidf.read_text())
    try:
        os.kill(pid, 0)
        deadline = time.time() + 30
        while time.time() < deadline:
            shells = [c for c in _limactl_calls(tmp_path) if c.startswith("shell")]
            if len(shells) >= 2:  # restarted after the port-forward exited
                break
            time.sleep(0.2)
        assert len(shells) >= 2, _limactl_calls(tmp_path)
        assert all(c == f"shell {VM} bash -s" for c in shells)
        r = _stand(tmp_path, "__platform", "platform_stop_forwards", env=env)
        assert r.returncode == 0, r.output
        assert not pidf.exists()
        assert _wait_gone(pid)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def test_print_forward_binds_localhost_and_starts_nothing(tmp_path):
    r = _stand(tmp_path, "--print", "__platform", "platform_forward", "codemie", "codemie", "8080", "28080")
    assert r.returncode == 0, r.output
    assert "kubectl port-forward --address 127.0.0.1 -n codemie svc/codemie 28080:8080" in r.stdout
    assert not (r.stand_home / "pids" / "forward-28080.pid").exists()
    assert _limactl_calls(tmp_path) == []


# --- doctor -----------------------------------------------------------------------------------------------------


def test_doctor_names_a_missing_limactl_with_its_fix(tmp_path):
    env = {"PATH": f"{tmp_path / 'empty'}{os.pathsep}/usr/bin{os.pathsep}/bin"}
    r = run_stand(["__platform", "platform_doctor"], tmp_path, env={**_profile_env(tmp_path), **env})
    assert r.returncode != 0
    assert re.search(r"limactl.*brew install lima", r.output), r.output


def test_contract_lists_every_verb_and_both_state_locations():
    text = (PLATFORMS / "CONTRACT.md").read_text()
    for verb in (
        "platform_doctor",
        "platform_up",
        "platform_status",
        "platform_down",
        "platform_exec",
        "platform_sync",
        "platform_fetch",
        "platform_forward",
        "platform_stop_forwards",
    ):
        assert verb in text
    assert "STAND_STATE_DIR" in text and "$STAND_HOME/state" in text
    lima = (PLATFORMS / "lima.sh").read_text()
    assert "STAND_STATE_DIR" in lima and "$STAND_HOME/state" in lima


# --- the capability probes (kind.sh), run with stub tools ---------------------------------------------------------

CAPS_TOOLS = {
    "kubectl": r"""#!/usr/bin/env bash
case "$1" in
  version) printf '{"serverVersion": {"gitVersion": "%s"}}\n' "$K8S_VERSION" ;;
  api-resources) printf 'podcertificaterequests.certificates.k8s.io\nclustertrustbundles.certificates.k8s.io\n' ;;
  config) printf 'kind-codemie-local-stand\n' ;;
esac
""",
    "jq": """#!/usr/bin/env bash
python3 -c 'import json, sys; print(json.load(sys.stdin)["serverVersion"]["gitVersion"])'
""",
    "docker": """#!/usr/bin/env bash
[ "$1" = inspect ] && echo true
exit 0
""",
    "curl": "#!/usr/bin/env bash\nexit 0\n",
    "stat": '#!/usr/bin/env bash\necho "$KUBECONFIG_MODE"\n',
}

NETCHECK_KUBECTL = r"""#!/usr/bin/env bash
case "$*" in
  *"get pod server"*) echo 10.0.0.9 ;;
  *"get pod allowed"*) echo Succeeded ;;
  *"get pod refused"*) echo "$REFUSED_PHASE" ;;
  *"logs refused"*) echo "$REFUSED_LOG" ;;
  *apply*) cat >/dev/null ;;
esac
exit 0
"""


def _tools(bin_dir: Path, tools: dict[str, str]) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name, text in tools.items():
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)


def _probe(tmp_path: Path, func: str, tools: dict[str, str], env: dict[str, str]) -> list[str]:
    """Print kind.sh's `func` script, then run it with the stub tools first on PATH; its output lines."""
    base = {"PATH": f"/usr/bin{os.pathsep}/bin", "KIND_PROBE_TIMEOUT": "5"}
    script = subprocess.run(
        ["bash", "-c", 'source "$1"; "$2"', "_", str(PLATFORMS / "lib" / "kind.sh"), func],
        env=base,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    _tools(tmp_path / "bin", tools)
    run_env = {**base, "PATH": f"{tmp_path / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin", **env}
    r = subprocess.run(["bash"], input=script, env=run_env, capture_output=True, text=True, timeout=60, check=False)
    return r.stdout.splitlines()


def _caps(tmp_path: Path, version: str, mode: str = "600") -> dict[str, str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("apiVersion: v1\n")
    env = {"K8S_VERSION": version, "KUBECONFIG": str(kubeconfig), "KUBECONFIG_MODE": mode}
    lines = _probe(tmp_path, "kind_capabilities_script", CAPS_TOOLS, env)
    return {line.split()[0]: line for line in lines}


@pytest.mark.parametrize(
    ("version", "result"),
    [("v1.33.4", "fail"), ("v1.34.0", "ok"), ("v1.37.2", "ok"), ("v1.38.0", "fail"), ("", "fail")],
)
def test_kubernetes_capability_holds_only_inside_the_supported_minors(tmp_path, version, result):
    line = _caps(tmp_path, version)["kubernetes"]
    assert line.split()[1] == result, line
    if version and result == "fail":
        assert "outside 1.34..1.37" in line


def test_kubeconfig_capability_needs_mode_600(tmp_path):
    caps = _caps(tmp_path / "a", "v1.35.0", mode="644")
    assert caps["kubeconfig"].startswith("kubeconfig fail") and "mode 644" in caps["kubeconfig"]
    caps = _caps(tmp_path / "b", "v1.35.0", mode="600")
    assert caps["kubeconfig"].startswith("kubeconfig ok")
    assert caps["podcertificate"] == "podcertificate ok" and caps["clustertrustbundle"] == "clustertrustbundle ok"


@pytest.mark.parametrize(
    ("phase", "log", "want"),
    [
        ("Succeeded", "", "networkpolicy fail NetworkPolicy not enforced: the unlabelled pod connected"),
        ("Failed", "TIMEOUT", "networkpolicy ok enforced"),
        ("Failed", "REFUSED", "networkpolicy ok enforced"),
    ],
)
def test_netcheck_is_ok_only_when_the_unlabelled_pod_is_refused(tmp_path, phase, log, want):
    lines = _probe(
        tmp_path, "kind_netcheck_script", {"kubectl": NETCHECK_KUBECTL}, {"REFUSED_PHASE": phase, "REFUSED_LOG": log}
    )
    assert lines[-1] == want, lines


def test_netcheck_with_an_unexplained_refusal_is_inconclusive(tmp_path):
    env = {"REFUSED_PHASE": "Failed", "REFUSED_LOG": "something else"}
    lines = _probe(tmp_path, "kind_netcheck_script", {"kubectl": NETCHECK_KUBECTL}, env)
    assert lines[-1].startswith("networkpolicy fail inconclusive"), lines


# --- platform_up's capability gate ---------------------------------------------------------------------------------
# platform_up runs in the real entrypoint (`stand __platform eval ...`) with limactl stubbed and platform_exec faked: the
# cluster script answers a cluster id, the capabilities script FAKE_CAPS, the netcheck FAKE_NETCHECK (and leaves a mark).

FAKE_UP = r"""
_lima_sh() { cat >/dev/null; }
platform_exec() {
  local s
  s=$(cat)
  case "$s" in
    *cluster-created*) printf 'cluster-id %s\n' "$FAKE_CLUSTER_ID" ;;
    *"kubeconfig ok"*) printf '%s\n' "$FAKE_CAPS" ;;
    *only-allowed*) echo ran >>"$FAKE_MARK"; printf '%s\n' "$FAKE_NETCHECK" ;;
  esac
}
platform_up
"""
ALL_OK = "\n".join(
    [
        "kubernetes ok v1.35.0",
        "podcertificate ok",
        "clustertrustbundle ok",
        "kvm ok",
        "registry ok localhost:5001",
        "kubeconfig ok /state/kubeconfig",
    ]
)


def _platform_up(
    tmp_path: Path,
    caps: str = ALL_OK,
    netcheck: str = "networkpolicy ok enforced",
    cluster_id: str = "c1",
    running: bool = True,
    env: dict[str, str] | None = None,
):
    full = {
        "FAKE_CAPS": caps,
        "FAKE_NETCHECK": netcheck,
        "FAKE_CLUSTER_ID": cluster_id,
        "FAKE_MARK": str(tmp_path / "netcheck.ran"),
        "BACKEND_PORT": "28080",
        **(env or {}),
    }
    if running:
        listing = tmp_path / "list.out"
        listing.write_text("Running\n")
        full["LIMA_LIST_OUT"] = str(listing)
    return _stand(tmp_path, "__platform", "eval", FAKE_UP, env=full)


def _record(tmp_path: Path, text: str) -> None:
    home = tmp_path / "home" / ".codemie-local-stand"
    home.mkdir(parents=True, exist_ok=True)
    (home / "capabilities").write_text(text)


def test_platform_up_passes_when_every_capability_holds(tmp_path):
    r = _platform_up(tmp_path)
    assert r.returncode == 0, r.output
    assert (tmp_path / "netcheck.ran").exists(), "a cluster without a passing record is probed"


def test_platform_up_stops_naming_a_capability_that_fails(tmp_path):
    caps = ALL_OK.replace("kvm ok", "kvm fail /dev/kvm missing on node n1")
    r = _platform_up(tmp_path, caps=caps)
    assert r.returncode != 0
    assert "kvm: /dev/kvm missing on node n1" in r.stderr
    assert "codeminion-stand down" in r.stderr


def test_platform_up_stops_when_the_netcheck_records_nothing(tmp_path):
    r = _platform_up(tmp_path, netcheck="")
    assert r.returncode != 0
    assert "networkpolicy: not checked" in r.stderr


def test_platform_up_reprobes_networkpolicy_on_a_changed_cluster(tmp_path):
    _record(tmp_path, "cluster ok 1 old-id\nnetworkpolicy ok 1 enforced\n")
    r = _platform_up(tmp_path, cluster_id="new-id")
    assert r.returncode == 0, r.output
    assert (tmp_path / "netcheck.ran").exists()


def test_platform_up_keeps_a_passing_probe_of_the_same_cluster(tmp_path):
    _record(tmp_path, "cluster ok 1 c1\nnetworkpolicy ok 1 enforced\n")
    r = _platform_up(tmp_path, cluster_id="c1")
    assert r.returncode == 0, r.output
    assert not (tmp_path / "netcheck.ran").exists()


# --- the backend port lima.yaml forwards is fixed when the VM is created ---------------------------------------------


def test_platform_up_records_the_backend_port_of_a_new_vm(tmp_path):
    r = _platform_up(tmp_path, running=False, env={"BACKEND_PORT": "28080"})
    assert r.returncode == 0, r.output
    assert any(c.startswith(f"create --name={VM} ") for c in _limactl_calls(tmp_path))
    assert (r.stand_home / "lima-backend-port").read_text().strip() == "28080"


def test_platform_up_refuses_a_backend_port_the_vm_does_not_forward(tmp_path):
    home = tmp_path / "home" / ".codemie-local-stand"
    home.mkdir(parents=True)
    (home / "lima-backend-port").write_text("28080\n")
    r = _platform_up(tmp_path, env={"BACKEND_PORT": "29000"})
    assert r.returncode != 0
    assert "28080" in r.stderr and "29000" in r.stderr and "codeminion-stand down" in r.stderr
    assert not (tmp_path / "netcheck.ran").exists()
