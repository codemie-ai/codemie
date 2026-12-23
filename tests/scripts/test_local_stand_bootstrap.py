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

"""The bootstrap host component of the local stand (EPMCDME-17754, AC12, AC19).

The printed apply script of `bootstrap` runs on the host against a stub HTTP server. The platform is a fake
(`STAND_PLATFORM_FILE`): `platform_exec` runs the in-cluster part with the local bash in an empty environment and a
fake state dir. A `kubectl` stub answers `port-forward` by naming the stub server's port and `get secret` with the
superadmin's email and password; a `curl` wrapper records its argv. The superadmin is the one of the backend dotenv
file (`BACKEND_ENV_FILE`): the stand creates no other user and writes no credentials file.
"""

from __future__ import annotations

import base64
import json
import secrets
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.scripts.local_stand_util import STAND_DIR, run_stand, stub_calls

COMPONENT = STAND_DIR / "components" / "bootstrap" / "component.sh"
APPLY_START = "--- apply script of bootstrap ---"
APPLY_END = "--- end of apply script of bootstrap ---"
ADMIN_EMAIL = "s0-admin@stand.local"
ON, OFF = "s0-codeminions", "s0-codeminions-off"
# the default components up to bootstrap, as a test profile (ui is a later task)
TO_BOOTSTRAP = "pki substrate gateway sandbox backend bootstrap"

FAKE_PLATFORM = r"""
platform_exec() {
  local script
  script=$(cat)
  printf 'exec\n' >>"$FAKE_LOG"
  env -i PATH="$PATH" HOME="$HOME" STAND_STATE_DIR="$FAKE_STATE" bash -c "$script"
}
"""


class StubBackend:
    """A stub of the backend's HTTP API: answers per (method, path), records every request."""

    def __init__(self, admin_pw: str) -> None:
        self.admin_pw = admin_pw
        self.requests: list[dict[str, object]] = []
        self._lock = threading.Lock()
        self.overrides: dict[tuple[str, str], tuple[int, object]] = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                with stub._lock:
                    stub.requests.append(
                        {
                            "method": self.command,
                            "path": self.path,
                            "auth": self.headers.get("Authorization"),
                            "body": body,
                        }
                    )
                status, answer = stub.answer(self.command, self.path, body, self.headers.get("Authorization"))
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def answer(self, method: str, path: str, body: object, auth: str | None) -> tuple[int, object]:
        if (method, path) in self.overrides:
            return self.overrides[(method, path)]
        if (method, path) == ("POST", "/v1/local-auth/login"):
            if body == {"email": ADMIN_EMAIL, "password": self.admin_pw}:
                return 200, {"access_token": "admin-tok"}
            return 401, {"error": "bad login"}
        if auth != "Bearer admin-tok":
            return 401, {"error": "no token"}
        if (method, path) == ("GET", "/v1/user"):
            return 200, {"user_id": "u1", "is_admin": False}
        return 200, {}

    def calls(self, method: str, path: str) -> list[dict[str, object]]:
        with self._lock:
            return [r for r in self.requests if r["method"] == method and r["path"] == path]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def backend() -> Iterator[StubBackend]:
    stub = StubBackend(secrets.token_hex(24))
    yield stub
    stub.close()


def _setup(tmp_path: Path, backend: StubBackend, routers: str | None) -> dict:
    state = tmp_path / "vmstate"
    state.mkdir()
    dotenv = tmp_path / "dotenv-of-the-backend"
    dotenv.write_text(f"SUPERADMIN_EMAIL={ADMIN_EMAIL}\nSUPERADMIN_PASSWORD={backend.admin_pw}\nOTHER_KEY=not-read\n")
    stand_home = tmp_path / "standhome"
    (stand_home / "state").mkdir(parents=True)
    if routers is not None:
        (stand_home / "state" / "routers.env").write_text(routers + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    kubectl = bin_dir / "kubectl"
    b64 = {
        k: base64.b64encode(v.encode()).decode()
        for k, v in {"email": ADMIN_EMAIL, "password": backend.admin_pw}.items()
    }
    kubectl.write_text(
        "#!/bin/bash\n"
        f'printf "%s\\n" "$*" >> "{bin_dir}/kubectl.calls"\n'
        'case "$*" in *port-forward*)\n'
        f'  echo "Forwarding from 127.0.0.1:{backend.port} -> 8080"; exec sleep 300 ;;\n'
        f'*"get secret"*"jsonpath={{.data.email}}"*) printf %s {b64["email"]} ;;\n'
        f'*"get secret"*"jsonpath={{.data.password}}"*) printf %s {b64["password"]} ;;\n'
        "esac\n"
    )
    curl = bin_dir / "curl"
    curl.write_text(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "{bin_dir}/curl.calls"\nexec /usr/bin/curl "$@"\n')
    for p in (kubectl, curl):
        p.chmod(0o755)
    platform = tmp_path / "fake-platform.sh"
    platform.write_text(FAKE_PLATFORM)
    return {"state": state, "stand_home": stand_home, "bin": bin_dir, "platform": platform, "dotenv": dotenv}


def _script(tmp_path: Path, fx: dict, backend: StubBackend, snippet: str, extra: dict | None = None) -> str:
    profiles = tmp_path / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "to-bootstrap.env").write_text(f': "${{STAND_COMPONENTS:={TO_BOOTSTRAP}}}"\n')
    env = {
        "STAND_HOME": str(fx["stand_home"]),
        "BACKEND_PORT": str(backend.port),
        "STAND_PROFILES_DIR": str(profiles),
        "STAND_PROFILE": "to-bootstrap",
        "BACKEND_ENV_FILE": str(fx["dotenv"]),
        **(extra or {}),
    }
    r = run_stand(["--print", "up", "bootstrap"], tmp_path / "print", env=env)
    assert r.returncode == 0, r.output
    assert APPLY_START in r.stdout, r.output
    script = r.stdout.split(APPLY_START + "\n", 1)[1].split(APPLY_END, 1)[0].rstrip()
    assert script.endswith("c_apply\n}"), script[-200:]
    return script[: -len("c_apply\n}")] + snippet + "\n}\n"


def _run(
    tmp_path: Path,
    backend: StubBackend,
    routers: str | None,
    snippet: str = "c_apply",
    fx: dict | None = None,
    extra: dict | None = None,
):
    fx = fx or _setup(tmp_path, backend, routers)
    script = _script(tmp_path, fx, backend, snippet, extra)
    env = {
        "PATH": f"{fx['bin']}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "STAND_PLATFORM_FILE": str(fx["platform"]),
        "FAKE_STATE": str(fx["state"]),
        "FAKE_LOG": str(tmp_path / "fake.log"),
    }
    r = subprocess.run(["bash"], input=script, env=env, capture_output=True, text=True, timeout=120, check=False)
    return r, fx


ROUTERS_NONE = "ADMIN_PROJECTS=0 PROJECTS=0 USER_SESSIONS=0"
ROUTERS_REF = "ADMIN_PROJECTS=1 PROJECTS=1 USER_SESSIONS=0"
ROUTERS_ALL = "ADMIN_PROJECTS=1 PROJECTS=1 USER_SESSIONS=1"


def _no_secret_shown(r, backend: StubBackend, fx: dict):
    out = r.stdout + r.stderr
    argv = "\n".join(stub_calls(fx["bin"], "curl") + stub_calls(fx["bin"], "kubectl"))
    assert backend.admin_pw not in out
    assert backend.admin_pw not in argv


# --- declaration ---


def test_bootstrap_declaration():
    out = subprocess.run(
        ["bash", "-c", 'source "$1"; printf "%s|%s" "$KIND" "$NEEDS"', "_", str(COMPONENT)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "host|backend"


# --- apply: the superadmin of the backend dotenv file, in the cluster (AC12) ---


def test_apply_creates_no_user_and_writes_no_credentials_file(tmp_path, backend):
    r, fx = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not backend.calls("POST", "/v1/admin/users")
    assert not (fx["stand_home"] / "credentials").exists()
    assert not any(p.name == "credentials" for p in fx["state"].rglob("*"))
    assert "SUPERADMIN_EMAIL" in r.stdout and "SUPERADMIN_PASSWORD" in r.stdout
    _no_secret_shown(r, backend, fx)


def test_apply_runs_the_superadmin_calls_through_platform_exec_and_a_cluster_forward(tmp_path, backend):
    r, fx = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "exec" in (tmp_path / "fake.log").read_text().splitlines()
    kubectl = stub_calls(fx["bin"], "kubectl")
    assert any("port-forward" in c and "svc/codemie" in c for c in kubectl)
    # the cluster part reads the login from the backend's Secret, not from an argument
    assert any("get secret" in c and "jsonpath={.data.password}" in c for c in kubectl)
    paths = {(q["method"], q["path"]) for q in backend.requests if q["auth"] == "Bearer admin-tok"}
    assert ("POST", "/v1/projects") in paths
    assert ("PUT", f"/v1/admin/codeminions/projects/{ON}") in paths
    assert ("PUT", f"/v1/admin/codeminions/projects/{OFF}") in paths
    puts = {q["path"]: q["body"] for q in backend.requests if q["method"] == "PUT" and "codeminions" in q["path"]}
    assert puts[f"/v1/admin/codeminions/projects/{ON}"] == {"enabled": True}
    assert puts[f"/v1/admin/codeminions/projects/{OFF}"] == {"enabled": False}


def test_the_superadmin_is_granted_both_projects(tmp_path, backend):
    r, _ = _run(tmp_path, backend, ROUTERS_ALL)
    assert r.returncode == 0, r.stdout + r.stderr
    granted = {q["body"]["project_name"] for q in backend.calls("POST", "/v1/admin/users/u1/projects")}
    assert granted == {ON, OFF}
    assert not backend.calls("PUT", "/v1/admin/users/u1")  # the role is not touched
    assert backend.calls("GET", "/v1/codeminions/sessions")[0]["auth"] == "Bearer admin-tok"


def test_without_the_user_sessions_router_the_admin_route_is_probed(tmp_path, backend):
    r, _ = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode == 0, r.stdout + r.stderr
    assert backend.calls("GET", "/v1/admin/codeminions/sessions")[0]["auth"] == "Bearer admin-tok"


def test_apply_reads_only_the_two_superadmin_keys_of_the_dotenv_file(tmp_path, backend):
    r, fx = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "not-read" not in r.stdout + r.stderr
    assert "not-read" not in "\n".join(stub_calls(fx["bin"], "curl") + stub_calls(fx["bin"], "kubectl"))


def test_a_dotenv_file_without_the_superadmin_fails_naming_the_keys(tmp_path, backend):
    fx = _setup(tmp_path, backend, ROUTERS_REF)
    fx["dotenv"].write_text("OTHER_KEY=1\n")
    r, _ = _run(tmp_path, backend, ROUTERS_REF, fx=fx)
    assert r.returncode != 0
    assert "SUPERADMIN_EMAIL" in r.stderr and "SUPERADMIN_PASSWORD" in r.stderr
    _no_secret_shown(r, backend, fx)


# --- the gated probe and the router record (AC19) ---


def test_gated_probe_404_fails_naming_the_feature_flag(tmp_path, backend):
    backend.overrides[("GET", "/v1/admin/codeminions/sessions")] = (404, {"error": {"message": "Not found"}})
    r, fx = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode != 0
    assert "FEATURE_CODEMINIONS" in r.stderr
    _no_secret_shown(r, backend, fx)


def test_gated_probe_403_fails_naming_the_admin_role(tmp_path, backend):
    backend.overrides[("GET", "/v1/admin/codeminions/sessions")] = (403, {"error": {"message": "Forbidden"}})
    r, _ = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode != 0
    assert "403" in r.stderr and "role admin" in r.stderr


def test_gated_probe_403_fails_naming_the_project_member_role(tmp_path, backend):
    backend.overrides[("GET", "/v1/codeminions/sessions")] = (403, {"error": {"message": "Forbidden"}})
    r, _ = _run(tmp_path, backend, ROUTERS_ALL)
    assert r.returncode != 0
    assert "403" in r.stderr and f"member of project {ON}" in r.stderr


def test_recorded_admin_projects_router_answering_404_fails_naming_the_feature_flag(tmp_path, backend):
    backend.overrides[("PUT", f"/v1/admin/codeminions/projects/{ON}")] = (404, {"error": {"message": "Not found"}})
    r, fx = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode != 0
    assert "FEATURE_CODEMINIONS" in r.stderr


def test_recorded_projects_router_answering_404_fails_naming_the_feature_flag(tmp_path, backend):
    backend.overrides[("GET", f"/v1/codeminions/projects/{ON}")] = (404, {"error": {"message": "Not found"}})
    r, _ = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode != 0
    assert "FEATURE_CODEMINIONS" in r.stderr and f"/v1/codeminions/projects/{ON}" in r.stderr


def test_a_missing_project_is_not_blamed_on_the_feature_flag(tmp_path, backend):
    backend.overrides[("PUT", f"/v1/admin/codeminions/projects/{ON}")] = (
        404,
        {"error": {"message": "Project not found"}},
    )
    r, _ = _run(tmp_path, backend, ROUTERS_REF)
    assert r.returncode != 0
    assert "FEATURE_CODEMINIONS" not in r.stderr and ON in r.stderr


def test_recorded_absent_routers_are_skipped_and_reported(tmp_path, backend):
    r, _ = _run(tmp_path, backend, ROUTERS_NONE)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not [q for q in backend.requests if q["path"].startswith("/v1/admin/codeminions/projects")]
    assert not [q for q in backend.requests if q["path"].startswith("/v1/codeminions/projects")]
    assert "skipped" in r.stdout
    assert "admin projects router" in r.stdout and "projects router" in r.stdout


def test_apply_without_the_router_record_says_to_run_doctor(tmp_path, backend):
    r, _ = _run(tmp_path, backend, None)
    assert r.returncode != 0
    assert "codeminion-stand doctor" in r.stderr


# --- ready and delete ---


def test_ready_needs_a_passing_probe_for_the_superadmin(tmp_path, backend):
    fx = _setup(tmp_path, backend, ROUTERS_REF)
    r, _ = _run(tmp_path, backend, ROUTERS_REF, "c_ready", fx=fx)
    assert r.returncode == 0, r.stdout + r.stderr
    backend.overrides[("GET", "/v1/admin/codeminions/sessions")] = (404, {"error": {"message": "Not found"}})
    r, _ = _run(tmp_path, backend, ROUTERS_REF, "c_ready", fx=fx)
    assert r.returncode != 0
    _no_secret_shown(r, backend, fx)


def test_ready_fails_when_the_dotenv_password_is_wrong(tmp_path, backend):
    fx = _setup(tmp_path, backend, ROUTERS_REF)
    fx["dotenv"].write_text(f"SUPERADMIN_EMAIL={ADMIN_EMAIL}\nSUPERADMIN_PASSWORD=not-the-password\n")
    r, _ = _run(tmp_path, backend, ROUTERS_REF, "c_ready", fx=fx)
    assert r.returncode != 0
    assert "401" in r.stderr
    assert "not-the-password" not in r.stdout + r.stderr


def test_delete_leaves_the_backend_and_writes_nothing_on_the_host(tmp_path, backend):
    fx = _setup(tmp_path, backend, ROUTERS_REF)
    r, _ = _run(tmp_path, backend, ROUTERS_REF, "c_delete", fx=fx)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (fx["stand_home"] / "credentials").exists()
    assert not backend.requests


def test_bootstrap_http_calls_retry_transport_errors_but_not_http_statuses():
    # a backend re-apply replaces the pod and the forward restarts; a login in that gap used to fail bootstrap
    text = COMPONENT.read_text()
    assert "--retry-connrefused" in text and "--retry-all-errors" in text
    curls = [line for line in text.splitlines() if "curl -sS" in line]
    assert curls and all('"${_BS_RETRY[@]}"' in line for line in curls), curls
    assert all("--fail" not in line and " -f " not in line for line in curls), "an HTTP status must not be retried"
