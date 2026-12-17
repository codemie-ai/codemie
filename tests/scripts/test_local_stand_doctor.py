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

"""`codeminion-stand doctor`: one line per problem with its fix, non-zero on any (EPMCDME-17754, AC11).

Everything the host would answer is a stub (lsof, limactl, sysctl); the backend ref is a fixture git repository.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from tests.scripts.local_stand_util import run_stand

MANIFEST = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: codemie
spec:
  template:
    spec:
      initContainers:
        - name: wait-for-db
          image: busybox
          env:
            - name: INIT_PRESENT_NAME
              value: "1"
      containers:
        - name: codemie
          image: codemie:latest
          ports:
            - name: http
              containerPort: 8080
          env:
            - name: LITERAL_PRESENT_NAME
              value: "x"
            - name: CODEMINIONS_SUBSTRATE_ENDPOINT
              value: "y"
            - name: FEATURE_CODEMINIONS
              value: "true"
            - name: lower_case_not_env
              value: "z"
          volumeMounts:
            - name: data
              mountPath: /data
      volumes:
        - name: data
          emptyDir: {}
---
apiVersion: v1
kind: Service
metadata:
  name: codemie
spec:
  ports:
    - name: web
      port: 8080
"""

PY_CONFIG = '''\
LITERAL_PRESENT_NAME = "v"
INIT_PRESENT_NAME = "v"
_PREFIX = "CODEMINIONS_SUBSTRATE_"
lowercase_setting: bool = False
assigned_setting = 1
'''

FLOW_MANIFEST = """\
apiVersion: apps/v1
kind: Deployment
metadata: {name: codemie}
spec:
  template:
    spec:
      containers:
      - name: codemie
        env:
        - {name: LITERAL_PRESENT_NAME, value: "x"}
        - {name: PLANTED_FLOW_UNKNOWN, valueFrom: {secretKeyRef: {name: nested-secret, key: k}}}
        # - {name: COMMENTED_OUT_NAME, value: "x"}
        - { name: "QUOTED_UNKNOWN", value: "x" }
        - {name: LOWERCASE_SETTING, value: "true"}
        - {name: ASSIGNED_SETTING, value: "1"}
        - {name: SSL_CERT_FILE, value: /run/trust/ca-bundle.pem}
        - {name: REQUESTS_CA_BUNDLE, value: /run/trust/ca-bundle.pem}
        - {name: SSL_CERT_DIR, value: /run/trust}
        - {name: PGDATA, value: /var/lib/postgresql/data/pgdata}
        ports:
        - {name: http, containerPort: 8080}
        volumeMounts:
        - {name: flow-volume, mountPath: /data}
      volumes:
      - {name: flow-volume, emptyDir: {}}
"""

CUSTOMER_CONFIG = 'FLAGS = ["features:codeminions", "features:other"]\n'

REF = "EPMCDME-17754_s1-agent-in-chat"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(repo), *args],
        check=True,
        capture_output=True,
    )


def _backend(tmp_path: Path, routers: tuple[str, ...] = ()) -> Path:
    repo = tmp_path / "backend"
    shutil.rmtree(repo, ignore_errors=True)
    cfg = repo / "src" / "codemie" / "configs"
    cfg.mkdir(parents=True)
    (cfg / "config.py").write_text(PY_CONFIG)
    (cfg / "customer_config.py").write_text(CUSTOMER_CONFIG)
    for name in routers:
        path = repo / "src" / "codemie" / "rest_api" / "routers" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# router\n")
    (repo / "pyproject.toml").write_text('[tool.poetry.dependencies]\ncodemie-enterprise = {version = "2.3.49"}\n')
    _git(repo, "init", "-q", "-b", REF)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "fixture")
    return repo


def _components(tmp_path: Path, manifest: str | None = MANIFEST) -> Path:
    comp = tmp_path / "components"
    comp.mkdir(exist_ok=True)
    if manifest is not None:
        (comp / "backend" / "manifests").mkdir(parents=True, exist_ok=True)
        (comp / "backend" / "manifests" / "deployment.yaml").write_text(manifest)
    return comp


def _platform(tmp_path: Path, body: str = "return 0", name: str = "platform.sh") -> Path:
    path = tmp_path / name
    path.write_text(f"platform_doctor() {{ {body}; }}\n")
    return path


def _doctor(tmp_path: Path, env: dict[str, str] | None = None, stubs: dict[str, dict] | None = None):
    """Run doctor against a healthy fixture; individual tests override one thing."""
    sources = tmp_path / "sources"
    (sources / "runtime").mkdir(parents=True, exist_ok=True)
    (sources / "ui").mkdir(parents=True, exist_ok=True)
    wheel = tmp_path / "codemie_enterprise.whl"
    wheel.write_text("w")
    dotenv = tmp_path / "dotenv-of-the-backend"
    dotenv.write_text("SUPERADMIN_EMAIL=admin@dummy.example\nSUPERADMIN_PASSWORD=DUMMY-password-1234\n")
    base = {
        "BACKEND_ENV_FILE": str(dotenv),
        "RUNTIME_SRC": str(sources / "runtime"),
        "UI_SRC": str(sources / "ui"),
        "BACKEND_SRC": str(tmp_path / "backend"),
        "BACKEND_REF": REF,
        "STAND_COMPONENTS_DIR": str(tmp_path / "components"),
        "STAND_PLATFORM_FILE": str(_platform(tmp_path, name="platform-ok.sh")),
        "CODEMIE_ENTERPRISE_WHEEL": str(wheel),
        "POETRY_CACHE_DIR": str(tmp_path / "poetry-cache"),
        "UI_PORT": "25173",
        "BACKEND_PORT": "28080",
    }
    if not (tmp_path / "components").exists():
        _components(tmp_path)
    if not (tmp_path / "backend").exists():
        _backend(tmp_path, routers=("codeminions_admin_projects.py", "codeminions_user_sessions.py"))
    base.update(env or {})
    all_stubs = {"lsof": {"exit_code": 1}, "limactl": {}, "sysctl": {"stdout": str(64 * 2**30) + "\n"}}
    all_stubs.update(stubs or {})
    return run_stand(["doctor"], tmp_path, env=base, stubs=all_stubs)


def _problems(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("problem:")]


def test_healthy_host_passes_and_names_the_enterprise_source(tmp_path):
    r = _doctor(tmp_path)
    assert r.returncode == 0, r.output
    assert _problems(r.output) == []
    assert "enterprise package: CODEMIE_ENTERPRISE_WHEEL" in r.output


def test_a_dotenv_file_without_the_superadmin_is_a_problem_that_names_the_keys_only(tmp_path):
    dotenv = tmp_path / "no-superadmin"
    dotenv.write_text("SUPERADMIN_EMAIL=admin@dummy.example\nSUPERADMIN_PASSWORD=\nOTHER=secret-value-9999\n")
    r = _doctor(tmp_path, env={"BACKEND_ENV_FILE": str(dotenv)})
    assert r.returncode != 0
    problems = [p for p in _problems(r.output) if "SUPERADMIN" in p]
    assert len(problems) == 1 and "SUPERADMIN_PASSWORD" in problems[0] and "fix:" in problems[0]
    assert "SUPERADMIN_EMAIL" not in problems[0]
    assert "admin@dummy.example" not in r.output and "secret-value-9999" not in r.output


def test_a_missing_dotenv_file_is_a_problem(tmp_path):
    r = _doctor(tmp_path, env={"BACKEND_ENV_FILE": str(tmp_path / "absent")})
    assert r.returncode != 0
    assert any("BACKEND_ENV_FILE" in p and "fix:" in p for p in _problems(r.output))


def test_the_superadmin_password_is_never_printed(tmp_path):
    r = _doctor(tmp_path)
    assert r.returncode == 0, r.output
    assert "DUMMY-password-1234" not in r.output


def test_missing_sources_each_get_a_line_with_a_fix(tmp_path):
    r = _doctor(
        tmp_path,
        env={"RUNTIME_SRC": "", "UI_SRC": str(tmp_path / "nope"), "BACKEND_SRC": str(tmp_path / "nope2")},
    )
    assert r.returncode != 0
    text = "\n".join(_problems(r.output))
    assert "RUNTIME_SRC" in text and "UI_SRC" in text and "BACKEND_SRC" in text
    assert all("fix:" in line for line in _problems(r.output))


def test_backend_src_defaults_to_this_repository(tmp_path):
    r = _doctor(tmp_path, env={"BACKEND_SRC": "", "BACKEND_REF": "HEAD"})
    # this repository exists, so no BACKEND_SRC problem is reported for the default
    assert not [p for p in _problems(r.output) if "BACKEND_SRC" in p]


def test_foreign_ui_port_holder_is_named(tmp_path):
    lsof = "COMMAND PID USER FD TYPE\nnode 4242 me 20u IPv4\n"
    r = _doctor(tmp_path, stubs={"lsof": {"stdout": lsof}})
    assert r.returncode != 0
    ui = [p for p in _problems(r.output) if "25173" in p]
    assert ui and "node" in ui[0] and "4242" in ui[0] and "fix:" in ui[0]


def test_port_held_by_a_recorded_pid_is_accepted(tmp_path):
    pids = tmp_path / "home" / ".codemie-local-stand" / "pids"
    pids.mkdir(parents=True)
    (pids / "ui.pid").write_text("4242\n")
    (pids / "forward-28080.pid").write_text("4242\n")
    lsof = "COMMAND PID USER FD TYPE\nnode 4242 me 20u IPv4\n"
    r = _doctor(tmp_path, stubs={"lsof": {"stdout": lsof}})
    assert r.returncode == 0, r.output


def test_no_enterprise_source_is_a_problem(tmp_path):
    r = _doctor(tmp_path, env={"CODEMIE_ENTERPRISE_WHEEL": "", "GOOGLE_APPLICATION_CREDENTIALS": ""})
    assert r.returncode != 0
    assert any("enterprise" in p and "fix:" in p for p in _problems(r.output))


def test_enterprise_source_from_poetry_cache_wheel(tmp_path):
    cache = tmp_path / "poetry-cache" / "artifacts" / "ab" / "cd"
    cache.mkdir(parents=True)
    (cache / "codemie_enterprise-2.3.49-py3-none-any.whl").write_text("w")
    r = _doctor(tmp_path, env={"CODEMIE_ENTERPRISE_WHEEL": ""})
    assert r.returncode == 0, r.output
    assert "enterprise package: Poetry cache" in r.output


def test_enterprise_source_ignores_a_wheel_outside_poetry_artifacts(tmp_path):
    # only artifacts/ is searched: a find over the whole cache (virtualenvs) took a minute on every component call
    venv = tmp_path / "poetry-cache" / "virtualenvs" / "x" / "lib"
    venv.mkdir(parents=True)
    (venv / "codemie_enterprise-2.3.49-py3-none-any.whl").write_text("w")
    r = _doctor(tmp_path, env={"CODEMIE_ENTERPRISE_WHEEL": "", "GOOGLE_APPLICATION_CREDENTIALS": ""})
    assert r.returncode != 0
    assert "enterprise package: Poetry cache" not in r.output


def test_enterprise_source_from_google_credentials_never_prints_contents(tmp_path):
    cred = tmp_path / "adc.json"
    cred.write_text('{"private_key": "TOP-SECRET-VALUE"}')
    r = _doctor(tmp_path, env={"CODEMIE_ENTERPRISE_WHEEL": "", "GOOGLE_APPLICATION_CREDENTIALS": str(cred)})
    assert r.returncode == 0, r.output
    assert "enterprise package: GOOGLE_APPLICATION_CREDENTIALS" in r.output
    assert "TOP-SECRET-VALUE" not in r.output


def test_env_names_missing_from_the_ref_are_reported_and_prefix_and_feature_count(tmp_path):
    manifest = MANIFEST.replace("lower_case_not_env", "PLANTED_UNKNOWN_NAME")
    _backend(tmp_path, routers=("codeminions_projects.py",))
    r = _doctor(tmp_path, env={"STAND_COMPONENTS_DIR": str(_components(tmp_path, manifest))})
    assert r.returncode != 0
    problems = _problems(r.output)
    assert len(problems) == 1, r.output
    assert "PLANTED_UNKNOWN_NAME" in problems[0] and "fix:" in problems[0]


def test_container_volume_and_port_names_are_not_env_names(tmp_path):
    r = _doctor(tmp_path)
    assert r.returncode == 0, r.output
    for not_env in ("wait-for-db", "http", "web", "data", "lower_case_not_env"):
        assert not_env not in r.output


def test_flow_style_env_entries_are_checked_and_other_flow_names_are_not(tmp_path):
    _backend(tmp_path)
    r = _doctor(tmp_path, env={"STAND_COMPONENTS_DIR": str(_components(tmp_path, FLOW_MANIFEST))})
    assert r.returncode != 0
    problems = _problems(r.output)
    flagged = " ".join(problems)
    assert "PLANTED_FLOW_UNKNOWN" in flagged and "QUOTED_UNKNOWN" in flagged, r.output
    assert "LITERAL_PRESENT_NAME" not in flagged and "COMMENTED_OUT_NAME" not in flagged
    for not_env in ("nested-secret", "flow-volume", "http"):
        assert not_env not in r.output


def test_settings_fields_match_case_insensitively(tmp_path):
    _backend(tmp_path)
    r = _doctor(tmp_path, env={"STAND_COMPONENTS_DIR": str(_components(tmp_path, FLOW_MANIFEST))})
    flagged = " ".join(_problems(r.output))
    assert "LOWERCASE_SETTING" not in flagged and "ASSIGNED_SETTING" not in flagged, r.output


def test_library_read_names_are_allowlisted_but_similar_names_are_not(tmp_path):
    _backend(tmp_path)
    r = _doctor(tmp_path, env={"STAND_COMPONENTS_DIR": str(_components(tmp_path, FLOW_MANIFEST))})
    flagged = " ".join(_problems(r.output))
    assert "SSL_CERT_FILE" not in flagged and "REQUESTS_CA_BUNDLE" not in flagged, r.output
    assert "PGDATA" not in flagged, r.output
    assert "SSL_CERT_DIR" in flagged, r.output


def test_missing_backend_manifest_is_not_a_failure(tmp_path):
    comp = _components(tmp_path, manifest=None)
    r = _doctor(tmp_path, env={"STAND_COMPONENTS_DIR": str(comp)})
    assert r.returncode == 0, r.output


def test_routers_env_records_which_codeminions_routers_the_ref_has(tmp_path):
    _backend(tmp_path, routers=("codeminions_admin_projects.py", "codeminions_user_sessions.py"))
    r = _doctor(tmp_path)
    assert r.returncode == 0, r.output
    routers = (r.stand_home / "state" / "routers.env").read_text().split()
    assert routers == ["ADMIN_PROJECTS=1", "PROJECTS=0", "USER_SESSIONS=1"]


def test_low_host_memory_warns_without_failing(tmp_path):
    lima = '{"name":"other","status":"Running","memory":8589934592}\n{"name":"idle","status":"Stopped","memory":8589934592}\n'
    r = _doctor(
        tmp_path,
        env={"STAND_MEMORY_GIB": "24"},
        stubs={"sysctl": {"stdout": str(30 * 2**30) + "\n"}, "limactl": {"stdout": lima}},
    )
    assert r.returncode == 0, r.output
    warn = [line for line in r.output.splitlines() if line.startswith("warning:") and "memory" in line]
    assert warn and "fix:" in warn[0]


def test_enough_host_memory_is_silent(tmp_path):
    r = _doctor(tmp_path, env={"STAND_MEMORY_GIB": "24"})
    assert "warning:" not in r.output


def test_platform_problems_fail_doctor(tmp_path):
    plat = _platform(tmp_path, "echo 'platform: limactl not found; fix: brew install lima'; return 1")
    r = _doctor(tmp_path, env={"STAND_PLATFORM_FILE": str(plat)})
    assert r.returncode != 0
    assert "limactl not found" in r.output


def test_doctor_never_starts_or_stops_a_vm(tmp_path):
    r = _doctor(tmp_path)
    calls = (r.bin_dir / "limactl.calls").read_text().splitlines() if (r.bin_dir / "limactl.calls").exists() else []
    assert all(c.startswith("list") for c in calls)


# --- a running stand holds its own ports: the Lima host agent (BACKEND_PORT) and the UI's vite (a child of npx) ---

PORT_STUBS = r"""#!/usr/bin/env bash
# lsof -nP -iTCP:<port> -sTCP:LISTEN: the listener of each port from $LSOF_<port> ("<command> <pid>")
port=${2#-iTCP:}
v="LSOF_$port"
[ -n "${!v:-}" ] || exit 1
printf 'COMMAND PID USER FD TYPE\n%s me 20u IPv4\n' "${!v}"
"""
PS_STUB = r"""#!/usr/bin/env bash
# ps -o ppid= -p <pid> | ps -o command= -p <pid>: from $PS_PPID_<pid> and $PS_CMD_<pid>
pid=$4
case "$2" in
  ppid=) v="PS_PPID_$pid"; echo "${!v:-1}" ;;
  command=) v="PS_CMD_$pid"; echo "${!v:-unknown}" ;;
esac
"""


def _running_stand(tmp_path: Path, env: dict[str, str], pids: dict[str, str] | None = None):
    host = tmp_path / "host-tools"
    host.mkdir(exist_ok=True)
    for name, text in (("lsof", PORT_STUBS), ("ps", PS_STUB)):
        (host / name).write_text(text)
        (host / name).chmod(0o755)
    if pids:
        d = tmp_path / "home" / ".codemie-local-stand" / "pids"
        d.mkdir(parents=True, exist_ok=True)
        for name, pid in pids.items():
            (d / name).write_text(pid + "\n")
    path = f"{host}{os.pathsep}{tmp_path / 'stubs'}{os.pathsep}{os.environ.get('PATH', '')}"
    return _doctor(tmp_path, env={"PATH": path, "STAND_VM": "codemie-local-stand", **env})


HOSTAGENT = "limactl hostagent --pidfile /h/.lima/{vm}/ha.pid --socket /h/.lima/{vm}/ha.sock {vm}"


def test_a_running_stand_passes_doctor_on_its_own_ports(tmp_path):
    env = {
        "LSOF_25173": "node 5001",  # vite, started by the recorded npx
        "PS_PPID_5001": "4242",
        "LSOF_28080": "limactl 6001",  # the Lima host agent forwards the backend port
        "PS_CMD_6001": HOSTAGENT.format(vm="codemie-local-stand"),
    }
    r = _running_stand(tmp_path, env, pids={"ui.pid": "4242", "forward-28080.pid": "7001"})
    assert r.returncode == 0, r.output
    assert _problems(r.output) == []


def test_the_host_agent_of_another_vm_holds_the_backend_port(tmp_path):
    env = {"LSOF_28080": "limactl 6001", "PS_CMD_6001": HOSTAGENT.format(vm="other-vm")}
    r = _running_stand(tmp_path, env)
    assert r.returncode != 0
    assert [p for p in _problems(r.output) if "28080" in p and "6001" in p]


def test_the_host_agent_does_not_own_the_ui_port(tmp_path):
    env = {"LSOF_25173": "limactl 6001", "PS_CMD_6001": HOSTAGENT.format(vm="codemie-local-stand")}
    r = _running_stand(tmp_path, env)
    assert r.returncode != 0
    assert [p for p in _problems(r.output) if "25173" in p]


def test_a_process_not_started_by_the_stand_holds_the_ui_port(tmp_path):
    env = {"LSOF_25173": "node 5001", "PS_PPID_5001": "999"}
    r = _running_stand(tmp_path, env, pids={"ui.pid": "4242"})
    assert r.returncode != 0
    assert [p for p in _problems(r.output) if "25173" in p and "5001" in p]
