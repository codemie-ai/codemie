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

"""Component structure, shared names and the pki component of the local stand (EPMCDME-17754, AC3/AC12)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from tests.scripts.local_stand_util import STAND_DIR, run_stand, stub_bin, stub_calls

COMPONENTS_DIR = STAND_DIR / "components"
NAMES_ENV = COMPONENTS_DIR / "names.env"
# components this and earlier tasks must ship; the glob adds every later one
REQUIRED_COMPONENTS = {"pki", "substrate", "gateway"}


def _components() -> list[str]:
    found = {p.parent.name for p in COMPONENTS_DIR.glob("*/component.sh")}
    return sorted(found | REQUIRED_COMPONENTS)


def _component_kind(name: str) -> str:
    out = subprocess.run(
        ["bash", "-c", 'source "$1"; printf %s "$KIND"', "_", str(COMPONENTS_DIR / name / "component.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout


def _names_env() -> dict[str, str]:
    values = {}
    for line in NAMES_ENV.read_text().splitlines():
        m = re.match(r':\s+"\$\{(\w+):=(.*)\}"', line)
        if m:
            values[m.group(1)] = m.group(2)
    return values


# --- static scan: cluster components and names.env know nothing of the platform (AC3) ---

PLATFORM_WORDS = [r"\blimactl\b", r"\bkind\b", r"\bminikube\b", r"~/\.kube", r"KUBECONFIG=~"]


def _scanned_files() -> list[Path]:
    files = [NAMES_ENV]
    for c in _components():
        path = COMPONENTS_DIR / c / "component.sh"
        if not path.exists() or _component_kind(c) == "cluster":
            files.append(path)
    return files


@pytest.mark.parametrize("path", _scanned_files(), ids=lambda p: str(p.relative_to(STAND_DIR)))
def test_no_platform_words(path):
    assert path.exists(), f"missing {path}"
    text = path.read_text()
    hits = [w for w in PLATFORM_WORDS if re.search(w, text)]
    assert not hits, f"{path} names the platform: {hits}"


def test_kind_declaration_is_not_a_platform_word():
    assert not re.search(PLATFORM_WORDS[1], 'KIND=cluster\nKIND_CLUSTER="x"')


# --- every component.sh sources on the host without docker or kubectl and declares the contract (AC3) ---


@pytest.mark.parametrize("name", _components())
def test_component_sources_and_declares_contract(name):
    path = COMPONENTS_DIR / name / "component.sh"
    assert path.exists(), f"missing {path}"
    script = (
        "set -euo pipefail\n"
        "docker() { echo 'docker called' >&2; return 97; }\n"
        "kubectl() { echo 'kubectl called' >&2; return 97; }\n"
        'source "$1"\n'
        "declare -p NEEDS KIND INPUTS >/dev/null\n"
        "declare -F c_apply c_ready c_delete >/dev/null\n"
        'case "$KIND" in cluster | host) ;; *) echo "bad KIND=$KIND" >&2; exit 1 ;; esac\n'
    )
    r = subprocess.run(["bash", "-c", script, "_", str(path)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    assert "called" not in r.stderr


# --- names.env: every cross-component name, defined once ---

SHARED_NAMES = [
    "BACKEND_NS",
    "BACKEND_SA",
    "BACKEND_SERVICE",
    "BACKEND_SERVICE_PORT",
    "BACKEND_SPIFFE_ID",
    "BACKEND_E5_PORT",
    "E5_HOST",
    "GATEWAY_NS",
    "GATEWAY_NAME",
    "GW_HOST",
    "AINT_PORT",
    "ALLM_PORT",
    "AINT_AUDIENCE",
    "ALLM_AUDIENCE",
    "ACTOR_NS",
    "ATESPACE",
    "LLM_ROUTE_NS",
    "ROUTER_CLIENT_ID",
    "ROUTER_INGRESS_IDS",
    "STAND_WORKERS",
    "BACKEND_IMAGE_REPO",
    "SANDBOX_IMAGE_REPO",
    "SECRET_BACKEND_DB",
    "SECRET_BACKEND_ADMIN",
    "SECRET_BACKEND_JWT",
    "SECRET_BACKEND_E5_LISTENER",
    "SECRET_E5_GATEWAY_CLIENT",
    "SECRET_BACKEND_LITELLM",
]


def test_names_env_defines_shared_names():
    v = _names_env()
    missing = [n for n in SHARED_NAMES if n not in v]
    assert not missing


def test_names_env_resolves(tmp_path):
    r = run_stand(["info", "--print-config"], tmp_path)
    assert r.returncode == 0, r.output
    got = dict(re.findall(r"^(\w+)=(.*)$", r.stdout, re.M))
    assert got["BACKEND_SPIFFE_ID"] == "spiffe://cluster.local/ns/codemie/sa/codemie-backend"
    assert got["E5_HOST"] == "codemie.codemie.svc.cluster.local"
    assert got["BACKEND_SERVICE_PORT"] == "8080"
    assert got["ROUTER_INGRESS_IDS"] == got["BACKEND_SPIFFE_ID"]


def test_names_env_follows_an_overridden_namespace(tmp_path):
    r = run_stand(["info", "--print-config"], tmp_path, env={"BACKEND_NS": "other"})
    assert r.returncode == 0, r.output
    assert "BACKEND_SPIFFE_ID=spiffe://cluster.local/ns/other/sa/codemie-backend" in r.stdout


# --- pki (AC12) ---

APPLY_START = "--- apply script of pki ---"
APPLY_END = "--- end of apply script of pki ---"


def _pki_apply_script(tmp_path: Path) -> str:
    profiles = tmp_path / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "pki-only.env").write_text(': "${STAND_COMPONENTS:=pki}"\n')
    r = run_stand(
        ["--print", "up", "pki"],
        tmp_path,
        env={"STAND_PROFILES_DIR": str(profiles), "STAND_PROFILE": "pki-only"},
    )
    assert r.returncode == 0, r.output
    assert APPLY_START in r.stdout, r.output
    return r.stdout.split(APPLY_START + "\n", 1)[1].split(APPLY_END, 1)[0]


def _component_part(script: str) -> str:
    """The script text after the shared libraries: component.sh and the snippet."""
    return script.split('cd "$COMPONENT_DIR"', 1)[1]


def test_pki_declaration():
    out = subprocess.run(
        ["bash", "-c", 'source "$1"; printf "%s|%s" "$KIND" "$NEEDS"', "_", str(COMPONENTS_DIR / "pki/component.sh")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "cluster|"


def test_pki_apply_script_passes_secrets_by_file_only(tmp_path):
    body = _component_part(_pki_apply_script(tmp_path))
    assert "--from-literal" not in body
    assert not re.search(r"\$\(\s*cat\b|`\s*cat\b", body)
    assert not re.search(r"\$\(\s*openssl\s+rand", body)
    creates = [line for line in body.splitlines() if "create secret" in line and not line.lstrip().startswith("#")]
    assert creates
    for line in creates:
        assert "--from-file" in line, line
        assert "--dry-run=client -o yaml" in line, line


def _run_pki(tmp_path: Path, snippet: str, kubectl_exit: int = 0) -> tuple[subprocess.CompletedProcess, Path, Path]:
    script = _pki_apply_script(tmp_path / "print")
    assert script.rstrip().endswith("c_apply\n}"), script[-200:]
    script = script.rstrip()[: -len("c_apply\n}")] + snippet + "\n}\n"
    state = tmp_path / "state"
    src = state / "src" / "component-pki"
    if not src.exists():
        shutil.copytree(COMPONENTS_DIR / "pki", src)
    bin_dir = tmp_path / "bin"
    stub_bin(bin_dir, "kubectl", exit_code=kubectl_exit)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "STAND_STATE_DIR": str(state)}
    if shutil.which("openssl"):
        env["PATH"] += ":" + str(Path(shutil.which("openssl")).parent)
    r = subprocess.run(["bash"], input=script, env=env, capture_output=True, text=True, timeout=120, check=False)
    return r, state, bin_dir


needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")


@needs_openssl
def test_pki_apply_generates_private_secrets_and_never_shows_them(tmp_path):
    r, state, bin_dir = _run_pki(tmp_path, "c_apply")
    assert r.returncode == 0, r.stderr
    secrets = state / "secrets"
    assert stat.S_IMODE(secrets.stat().st_mode) == 0o700
    expected = {
        "db.password",
        "jwt-private.pem",
        "jwt-public.pem",
        "e5-ca.crt",
        "e5-server.crt",
        "e5-server.key",
        "e5-client.crt",
        "e5-client.key",
    }
    files = {p.name: p for p in secrets.iterdir() if p.is_file()}
    assert expected <= set(files)
    calls = "\n".join(stub_calls(bin_dir, "kubectl"))
    output = (r.stdout + r.stderr).replace(str(state), "<state>")
    for name, path in files.items():
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, name
        for line in path.read_text().splitlines():
            if len(line) >= 16 and not line.startswith("-----"):
                assert line not in calls, f"{name} content in kubectl argv"
                assert line not in output, f"{name} content printed"
    assert not re.search(r"[0-9a-fA-F]{9,}", output), output
    assert "--from-literal" not in calls
    created = [c for c in calls.splitlines() if c.startswith("-n") and "create secret" in c]
    assert {c.split()[1] for c in created} >= {"codemie", "agentgateway-system"}


@needs_openssl
def test_pki_apply_generates_once(tmp_path):
    r, state, _ = _run_pki(tmp_path, "c_apply")
    assert r.returncode == 0, r.stderr
    before = {p.name: p.read_bytes() for p in (state / "secrets").iterdir() if p.is_file()}
    r, state, _ = _run_pki(tmp_path, "c_apply")
    assert r.returncode == 0, r.stderr
    after = {p.name: p.read_bytes() for p in (state / "secrets").iterdir() if p.is_file()}
    assert before == after


def test_pki_ready_checks_the_secrets(tmp_path):
    r, _, bin_dir = _run_pki(tmp_path / "ok", "c_ready")
    assert r.returncode == 0, r.stderr
    assert any("get secret" in c for c in stub_calls(bin_dir, "kubectl"))
    r, _, _ = _run_pki(tmp_path / "missing", "c_ready", kubectl_exit=1)
    assert r.returncode != 0


def test_pki_delete_removes_secrets_not_namespaces(tmp_path):
    r, _, bin_dir = _run_pki(tmp_path, "c_delete")
    assert r.returncode == 0, r.stderr
    calls = stub_calls(bin_dir, "kubectl")
    assert any("delete secret" in c for c in calls)
    assert not any(re.search(r"delete (ns|namespace)\b", c) for c in calls)


# --- substrate (task 10) ---


def _print_up(tmp_path: Path, name: str, components: str) -> str:
    profiles = tmp_path / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "sub-only.env").write_text(f': "${{STAND_COMPONENTS:={components}}}"\n')
    r = run_stand(
        ["--print", "up", name], tmp_path, env={"STAND_PROFILES_DIR": str(profiles), "STAND_PROFILE": "sub-only"}
    )
    assert r.returncode == 0, r.output
    start, end = f"--- apply script of {name} ---", f"--- end of apply script of {name} ---"
    assert start in r.stdout, r.output
    return r.stdout.split(start + "\n", 1)[1].split(end, 1)[0]


def _substrate_script(tmp_path: Path) -> str:
    return _print_up(tmp_path, "substrate", "pki substrate")


def test_substrate_declaration():
    out = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; printf "%s|%s|%s|%s" "$KIND" "$NEEDS" "$DESTRUCTIVE_APPLY" "$INPUTS"',
            "_",
            str(COMPONENTS_DIR / "substrate/component.sh"),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    kind, needs, destructive, inputs = out.split("|", 3)
    assert (kind, needs, destructive) == ("cluster", "pki", "1")
    assert "SUBSTRATE_TAG" in inputs.split()


def test_substrate_install_consumes_the_platform_env(tmp_path):
    body = _component_part(_substrate_script(tmp_path))
    assert "SUBSTRATE_INSTALL_ENV" in body
    assert "ate-setup deploy ate-system" in body
    assert "ate-setup deploy demo" in body
    assert not re.search(r"\bATE_INSTALL_|KO_DOCKER_REPO", body)
    assert "--context" not in body
    # the checkout is the platform's: the component neither clones nor creates it
    assert "git clone" not in body
    assert "$STAND_STATE_DIR/substrate" in body


def test_substrate_keeps_the_demo_pool_and_exports_its_worker_image(tmp_path):
    body = _component_part(_substrate_script(tmp_path))
    assert "workerImage" in body
    assert "$STAND_STATE_DIR/WORKER_IMAGE" in body
    assert "SUBSTRATE_DEMO_NS" in body


def test_substrate_router_allowlist_has_the_backend_spiffe_id(tmp_path):
    script = _substrate_script(tmp_path)
    exported = re.search(r"^export BACKEND_SPIFFE_ID=(.*)$", script, re.M)
    assert exported, "BACKEND_SPIFFE_ID is not exported to the apply script"
    assert "sa/codemie-backend" in exported.group(1).replace("\\", "")
    body = _component_part(script)
    assert "--ingress-allowed-spiffe-ids" in body
    assert "BACKEND_SPIFFE_ID" in body
    assert "ROUTER_CLIENT_ID" in body


def test_substrate_router_policy_manifest_renders_with_the_shared_names(tmp_path):
    manifest = COMPONENTS_DIR / "substrate" / "manifests" / "networkpolicy-router.yaml"
    assert manifest.exists()
    r = run_stand(["__render", str(manifest)], tmp_path)
    assert r.returncode == 0, r.output
    assert "name: atenet-router" in r.stdout
    assert "kubernetes.io/metadata.name: codemie}" in r.stdout
    assert "codeminions.dev/router-client" in r.stdout
    assert "${" not in r.stdout


def test_substrate_apply_script_is_valid_bash(tmp_path):
    r = subprocess.run(["bash", "-n"], input=_substrate_script(tmp_path), capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


def test_substrate_applies_after_pki(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "sub-only.env").write_text(': "${STAND_COMPONENTS:=substrate pki}"\n')
    r = run_stand(["--print", "up"], tmp_path, env={"STAND_PROFILES_DIR": str(profiles), "STAND_PROFILE": "sub-only"})
    assert r.returncode == 0, r.output
    assert r.stdout.index("would apply pki") < r.stdout.index("would apply substrate")


# --- gateway (task 11) ---

GATEWAY_MANIFESTS = sorted((COMPONENTS_DIR / "gateway" / "manifests").glob("*.yaml"))


def _gateway_script(tmp_path: Path) -> str:
    return _print_up(tmp_path, "gateway", "pki gateway")


def test_gateway_declaration():
    out = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; printf "%s|%s|%s|%s|%s" "$KIND" "$NEEDS" "$INPUTS" "$EXTERNAL_FILES" "$SYNC_SOURCES"',
            "_",
            str(COMPONENTS_DIR / "gateway/component.sh"),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    kind, needs, inputs, external, sync = out.split("|", 4)
    assert (kind, needs) == ("cluster", "pki")
    for name in ("GATEWAY_API_VERSION", "AGENTGATEWAY_VERSION", "RUNTIME_SRC", "RUNTIME_REF"):
        assert name in inputs.split()
    assert external.endswith("/deploy/substrate/networkpolicy-gateway.yaml")
    assert "${RUNTIME_SRC}" in external
    assert sync.split() == ["RUNTIME_SRC:deploy/substrate"]


def test_gateway_ships_the_three_ported_manifests():
    assert {p.name for p in GATEWAY_MANIFESTS} == {"gateway.yaml", "route-policies.yaml", "e5-extauth.yaml"}


@pytest.mark.parametrize("manifest", GATEWAY_MANIFESTS, ids=lambda p: p.name)
def test_gateway_manifest_renders_with_names_env_only(tmp_path, manifest):
    r = run_stand(["__render", str(manifest)], tmp_path)
    assert r.returncode == 0, r.output
    assert "${" not in r.stdout, "an unrendered placeholder is left"


def test_gateway_listeners_follow_the_shared_names(tmp_path):
    r = run_stand(["__render", str(COMPONENTS_DIR / "gateway/manifests/gateway.yaml")], tmp_path)
    assert "name: integrations, namespace: agentgateway-system" in r.stdout
    for listener, port in (("a-int", "8080"), ("a-llm", "8081"), ("operator", "8090")):
        assert re.search(rf"name: {listener}\n\s+port: {port}\n", r.stdout), listener


def test_gateway_a_llm_route_goes_through_the_backends_e5_listener(tmp_path):
    r = run_stand(["__render", str(COMPONENTS_DIR / "gateway/manifests/route-policies.yaml")], tmp_path)
    assert "name: a-int-jwt" in r.stdout and "name: llm-jwt" in r.stdout
    assert "replacePrefixMatch: /v1/integration-gateway/llm/" in r.stdout
    assert "name: codemie-llm" in r.stdout
    assert "integration-stand" not in r.stdout


def test_gateway_e5_extauth_points_at_the_backend_listener(tmp_path):
    r = run_stand(["__render", str(COMPONENTS_DIR / "gateway/manifests/e5-extauth.yaml")], tmp_path)
    assert "static: {host: codemie.codemie.svc.cluster.local, port: 8443}" in r.stdout
    assert "name: e5-gateway-client" in r.stdout
    assert "failureMode: FailClosed" in r.stdout


def test_gateway_installs_crds_before_agentgateway(tmp_path):
    script = _gateway_script(tmp_path)
    body = _component_part(script)
    assert "gateway-api/releases/download/$GATEWAY_API_VERSION/standard-install.yaml" in body
    assert "helm upgrade -i" in body and '$_GW_CHART_BASE/$chart" --version "$AGENTGATEWAY_VERSION"' in body
    apply = body[body.index("\nc_apply() {") :]
    order = [
        apply.index(step)
        for step in ("_gw_gatewayapi", "_gw_release agentgateway-crds ", "_gw_release agentgateway agentgateway")
    ]
    assert order == sorted(order)
    assert re.search(r"^export GATEWAY_API_VERSION=v1\.6\.3$", script, re.M)
    assert re.search(r"^export AGENTGATEWAY_VERSION=v1\.8\.1$", script, re.M)


def test_gateway_helm_uses_the_stand_kubeconfig_not_a_context(tmp_path):
    body = _component_part(_gateway_script(tmp_path))
    assert "--kube-context" not in body and "--context" not in body


def test_gateway_policy_comes_from_the_synced_runtime_source(tmp_path):
    body = _component_part(_gateway_script(tmp_path))
    assert "/src/source-RUNTIME_SRC-deploy-substrate/networkpolicy-gateway.yaml" in body
    assert "PRIVATE_EGRESS_RULES" in body


def test_gateway_apply_script_is_valid_bash(tmp_path):
    r = subprocess.run(["bash", "-n"], input=_gateway_script(tmp_path), capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


def test_gateway_applies_after_pki(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "gwonly.env").write_text(': "${STAND_COMPONENTS:=gateway pki}"\n')
    r = run_stand(["--print", "up"], tmp_path, env={"STAND_PROFILES_DIR": str(profiles), "STAND_PROFILE": "gwonly"})
    assert r.returncode == 0, r.output
    assert r.stdout.index("would apply pki") < r.stdout.index("would apply gateway")


def test_gateway_catch_all_route_has_one_exact_match_per_allowed_upstream(tmp_path):
    script = _gateway_script(tmp_path)
    body = _component_part(script)
    assert re.search(r"^export GW_UPSTREAMS=", script, re.M)
    assert "x-codemie-upstream" in body and "x-codemie-tls" in body
    out = subprocess.run(
        [
            "bash",
            "-c",
            'GW_UPSTREAMS="a.example:80 b.example:443"; GITLAB_NS=g GATEWAY_NAME=n GATEWAY_NS=s; '
            'source "$1"; source "$2"; COMPONENT_DIR=$(dirname "$1"); _gw_integration_route',
            "_",
            str(COMPONENTS_DIR / "gateway/component.sh"),
            str(STAND_DIR / "lib/render.sh"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.count('value: "a.example:80"') == 2  # once for tls true, once for false
    assert out.stdout.count('value: "b.example:443"') == 2
    assert "name: integration," in out.stdout


def test_stand_syncs_declared_source_dirs_of_a_component():
    text = (STAND_DIR / "codeminion-stand").read_text()
    assert "SYNC_SOURCES" in text


# --- sandbox (task 12) ---

WORKER_IMAGE_REF = "registry.example/worker@sha256:" + "a" * 64
SANDBOX_DIGEST = "sha256:" + "b" * 64
FIXTURE_MANIFESTS = {
    "workerpool.yaml": (
        "apiVersion: v1\nkind: Namespace\nmetadata: {name: ${ACTOR_NS}}\n---\n"
        "spec:\n  replicas: ${STAND_WORKERS}\n  workerImage: '@WORKER_IMAGE@'\n  note: ${WORKER_IMAGE}\n"
    ),
    "actor-template.yaml": '# header\n{"metadata": {"name": "${TEMPLATE_NAME}"}, "image": "${RUNTIME_IMAGE}"}\n',
    "egress-policy.yaml": '{"rules": [{"hostnames": ["${GW_HOST}"], "port": ${AINT_PORT}}]}\n',
}


def _runtime_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "runtime"
    sub = repo / "deploy" / "substrate"
    sub.mkdir(parents=True)
    for name, text in FIXTURE_MANIFESTS.items():
        (sub / name).write_text(text)
    git = ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    subprocess.run([*git, "tag", "v1.2.3"], check=True)
    return repo


def _sandbox_print(tmp_path: Path, extra_env: dict[str, str] | None = None):
    profiles = tmp_path / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "sbx.env").write_text(': "${STAND_COMPONENTS:=pki substrate sandbox}"\n')
    env = {"STAND_PROFILES_DIR": str(profiles), "STAND_PROFILE": "sbx", **(extra_env or {})}
    r = run_stand(["--print", "up", "sandbox"], tmp_path, env=env)
    assert r.returncode == 0, r.output
    start, end = "--- apply script of sandbox ---", "--- end of apply script of sandbox ---"
    assert start in r.stdout, r.output
    return r, r.stdout.split(start + "\n", 1)[1].split(end, 1)[0]


def _sandbox_run(tmp_path: Path, repo: Path, snippet: str) -> subprocess.CompletedProcess:
    """Run the printed apply script of sandbox on the host with `snippet` instead of c_apply."""
    _, script = _sandbox_print(tmp_path / "print", {"RUNTIME_SRC": str(repo)})
    assert script.rstrip().endswith("c_apply\n}"), script[-200:]
    script = script.rstrip()[: -len("c_apply\n}")] + snippet + "\n}\n"
    state = tmp_path / "state"
    shutil.copytree(COMPONENTS_DIR / "sandbox", state / "src" / "component-sandbox", dirs_exist_ok=True)
    shutil.copytree(
        repo, state / "src" / "source-RUNTIME_SRC", dirs_exist_ok=True, ignore=shutil.ignore_patterns(".git")
    )
    (state / "WORKER_IMAGE").write_text(WORKER_IMAGE_REF + "\n")
    (state / "SANDBOX_IMAGE").write_text(f"localhost:5001/codeminions-sandbox@{SANDBOX_DIGEST}\n")
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path), "STAND_STATE_DIR": str(state)}
    return subprocess.run(["bash"], input=script, env=env, capture_output=True, text=True, timeout=60, check=False)


def test_sandbox_declaration():
    out = subprocess.run(
        [
            "bash",
            "-c",
            'source "$1"; printf "%s|%s|%s|%s|%s|%s" "$KIND" "$NEEDS" "$DESTRUCTIVE_APPLY" "$SYNC_SOURCES" '
            '"$INPUTS" "$EXTERNAL_FILES"',
            "_",
            str(COMPONENTS_DIR / "sandbox/component.sh"),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    kind, needs, destructive, sync, inputs, external = out.split("|", 5)
    assert (kind, needs, destructive) == ("cluster", "substrate", "1")
    assert sync.split() == ["RUNTIME_SRC:."]
    for name in ("RUNTIME_SRC", "RUNTIME_REF", "SANDBOX_IMAGE_REPO", "ATESPACE", "TEMPLATE_NAME", "STAND_WORKERS"):
        assert name in inputs.split()
    for f in ("workerpool", "actor-template", "egress-policy"):
        assert f"/deploy/substrate/{f}.yaml" in external


def test_sandbox_print_shows_the_sync_of_the_whole_runtime_source(tmp_path):
    repo = _runtime_repo(tmp_path)
    r, _ = _sandbox_print(tmp_path / "p", {"RUNTIME_SRC": str(repo)})
    sync = [line for line in r.stdout.splitlines() if "source-RUNTIME_SRC" in line]
    assert sync, r.output
    assert str(repo) in sync[0]
    assert "deploy/substrate" not in sync[0]  # the whole checkout (make image needs the sources), not a subdirectory


def test_sandbox_print_does_not_need_a_runtime_checkout(tmp_path):
    r, script = _sandbox_print(tmp_path)
    assert "source-RUNTIME_SRC" in r.stdout
    assert re.search(r"^export IMAGE_VERSION=", script, re.M)


def test_sandbox_image_version_is_computed_on_the_host(tmp_path):
    repo = _runtime_repo(tmp_path)
    _, script = _sandbox_print(tmp_path / "p", {"RUNTIME_SRC": str(repo)})
    m = re.search(r"^export IMAGE_VERSION=(.*)$", script, re.M)
    assert m, script[:500]
    want = subprocess.run(
        ["git", "-C", str(repo), "describe", "--tags", "--always", "--dirty"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert m.group(1).replace("\\", "") == want == "v1.2.3"


def test_sandbox_builds_smokes_then_pushes_by_digest(tmp_path):
    _, script = _sandbox_print(tmp_path)
    body = _component_part(script)
    assert 'make image IMAGE_VERSION="$IMAGE_VERSION"' in body
    smoke = body.index("make image-smoke")
    assert body.index("make image IMAGE_VERSION") < smoke < body.index("docker push")
    assert "build/image-smoke.id" in body
    assert "$STAND_STATE_DIR/SANDBOX_IMAGE" in body
    assert "@$digest" in body or "@${digest}" in body
    assert "docker save" not in body  # the image is built where the registry is reachable; nothing crosses the host


def test_sandbox_apply_applies_atespace_pool_template_in_order(tmp_path):
    _, script = _sandbox_print(tmp_path)
    body = _component_part(script)
    apply = body[body.index("c_apply() {") :]
    order = [apply.index(x) for x in ("_sbx_image", "_sbx_atespace", "_sbx_pool", "_sbx_template")]
    assert order == sorted(order)
    assert "ate create atespace" in body
    assert "--context" not in body


def test_sandbox_renders_the_runtime_manifests_with_the_worker_image(tmp_path):
    repo = _runtime_repo(tmp_path)
    r = _sandbox_run(tmp_path, repo, "_sbx_pool_manifest")
    assert r.returncode == 0, r.stderr
    assert f"workerImage: '{WORKER_IMAGE_REF}'" in r.stdout  # the @WORKER_IMAGE@ placeholder
    assert f"note: {WORKER_IMAGE_REF}" in r.stdout  # ${WORKER_IMAGE}
    assert "name: codemie-actors}" in r.stdout and "replicas: 3" in r.stdout
    assert "${" not in r.stdout and "@WORKER_IMAGE@" not in r.stdout


def test_sandbox_actor_template_refers_to_the_image_by_digest(tmp_path):
    repo = _runtime_repo(tmp_path / "a")
    r = _sandbox_run(tmp_path / "a", repo, "_sbx_template_body")
    assert r.returncode == 0, r.stderr
    assert f'"image": "localhost:5001/codeminions-sandbox@{SANDBOX_DIGEST}"' in r.stdout
    assert "# header" not in r.stdout  # comments are stripped: the body is plain JSON
    assert '"name": "session-host"' in r.stdout


def test_sandbox_egress_policy_renders_with_the_gateway_names(tmp_path):
    repo = _runtime_repo(tmp_path)
    r = _sandbox_run(tmp_path, repo, "_sbx_egress_policy")
    assert r.returncode == 0, r.stderr
    assert "integrations.agentgateway-system.svc.cluster.local" in r.stdout
    assert "${" not in r.stdout


def test_sandbox_without_a_worker_image_says_to_bring_up_substrate(tmp_path):
    repo = _runtime_repo(tmp_path)
    r = _sandbox_run(tmp_path, repo, 'rm -f "$STAND_STATE_DIR/WORKER_IMAGE"; _sbx_pool_manifest')
    assert r.returncode != 0
    assert "codeminion-stand up substrate" in r.stderr


def test_sandbox_apply_script_is_valid_bash(tmp_path):
    _, script = _sandbox_print(tmp_path)
    r = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


def test_sandbox_applies_after_substrate(tmp_path):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "sbxorder.env").write_text(': "${STAND_COMPONENTS:=sandbox substrate pki}"\n')
    r = run_stand(["--print", "up"], tmp_path, env={"STAND_PROFILES_DIR": str(profiles), "STAND_PROFILE": "sbxorder"})
    assert r.returncode == 0, r.output
    assert (
        r.stdout.index("would apply pki")
        < r.stdout.index("would apply substrate")
        < r.stdout.index("would apply sandbox")
    )


def test_stand_exports_a_component_host_exports_hook():
    text = (STAND_DIR / "codeminion-stand").read_text()
    assert "host_exports" in text


# --- backend LiteLLM settings ---

SANDBOX_REF = "localhost:5001/codeminions-sandbox@" + SANDBOX_DIGEST
LITELLM_DUMMIES = {
    "url": "https://litellm.dummy.example/v1",
    "app": "app-key-DUMMY-aaaa1111",
    "master": "master-key-DUMMY-bbbb2222",
    "proxy": "proxy-key-DUMMY-dddd4444",
    "tags": "tags-DUMMY-cccc3333",
}
SUPERADMIN_DUMMIES = {"email": "stand-admin@dummy.example", "password": "admin-pass-DUMMY-eeee5555"}
FAKE_LITELLM_ENV = (
    "# a fake backend dotenv file\n"
    f"SUPERADMIN_EMAIL={SUPERADMIN_DUMMIES['email']}\n"
    f'SUPERADMIN_PASSWORD="{SUPERADMIN_DUMMIES["password"]}"\n'
    f"LITE_LLM_URL={LITELLM_DUMMIES['url']}\n"
    f'export LITE_LLM_APP_KEY="{LITELLM_DUMMIES["app"]}" # comment\n'
    f"LITE_LLM_PROXY_APP_KEY={LITELLM_DUMMIES['proxy']}\n"
    f"LITE_LLM_MASTER_KEY='{LITELLM_DUMMIES['master']}'\n"
    f"LITE_LLM_TAGS_HEADER_VALUE={LITELLM_DUMMIES['tags']}\n"
)

# a kubectl that records argv, the standard input, and the content of every --from-file=<key>=<path> at call time
KUBECTL_RECORDER = r"""#!/usr/bin/env bash
d="$(dirname "$0")"
n=$(($(cat "$d/n" 2>/dev/null || echo 0) + 1))
echo "$n" >"$d/n"
printf '%s\n' "$*" >>"$d/kubectl.calls"
for a in "$@"; do
  case "$a" in
    --from-file=*=*) kv=${a#--from-file=}; printf '%s=%s\n' "${kv%%=*}" "$(cat "${kv#*=}")" >>"$d/fromfile.$n" ;;
    --from-file=*) for f in "${a#--from-file=}"/*; do [ -f "$f" ] && printf '%s=%s\n' "$(basename "$f")" "$(cat "$f")" >>"$d/fromfile.$n"; done ;;
  esac
done
cat >"$d/stdin.$n" || true
if [ -n "${KUBECTL_FAIL:-}" ] && printf '%s' "$*" | grep -q "$KUBECTL_FAIL"; then exit 1; fi
for w in deploy secret; do
  if [ -f "$d/out.$w" ] && printf '%s' "$*" | grep -q " get $w "; then cat "$d/out.$w"; fi
done
if [ -f "$d/kubectl.out" ]; then cat "$d/kubectl.out"; fi
exit 0
"""


def _recorder(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / "kubectl"
    path.write_text(KUBECTL_RECORDER)
    path.chmod(0o755)
    return bin_dir


def _recorded(bin_dir: Path) -> str:
    """Everything the recorder saw: argv, stdin and the --from-file contents."""
    parts = [p.read_text() for p in sorted(bin_dir.glob("fromfile.*")) + sorted(bin_dir.glob("stdin.*"))]
    calls = bin_dir / "kubectl.calls"
    return (calls.read_text() if calls.exists() else "") + "\n".join(parts)


def _from_files(bin_dir: Path) -> dict[str, str]:
    out = {}
    for p in sorted(bin_dir.glob("fromfile.*")):
        for line in p.read_text().splitlines():
            key, _, value = line.partition("=")
            out[key] = value
    return out


def _stand_print(tmp_path: Path, name: str, components: str, extra_env: dict[str, str] | None = None):
    profiles = tmp_path / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "llm-only.env").write_text(f': "${{STAND_COMPONENTS:={components}}}"\n')
    env = {"STAND_PROFILES_DIR": str(profiles), "STAND_PROFILE": "llm-only", **(extra_env or {})}
    r = run_stand(["--print", "up", name], tmp_path, env=env)
    assert r.returncode == 0, r.output
    start, end = f"--- apply script of {name} ---", f"--- end of apply script of {name} ---"
    assert start in r.stdout, r.output
    return r, r.stdout.split(start + "\n", 1)[1].split(end, 1)[0]


def _run_llm(
    tmp_path: Path,
    name: str,
    components: str,
    snippet: str,
    extra_env: dict[str, str] | None = None,
    state_files: dict[str, str] | None = None,
    fail: str = "",
):
    """Run the printed apply script of `name` on the host with `snippet` instead of c_apply and a kubectl recorder."""
    _, script = _stand_print(tmp_path / "print", name, components, extra_env)
    assert script.rstrip().endswith("c_apply\n}"), script[-200:]
    script = script.rstrip()[: -len("c_apply\n}")] + snippet + "\n}\n"
    state = tmp_path / "state"
    shutil.copytree(COMPONENTS_DIR / name, state / "src" / f"component-{name}", dirs_exist_ok=True)
    for rel, text in (state_files or {}).items():
        f = state / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    bin_dir = _recorder(tmp_path / "bin")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "STAND_STATE_DIR": str(state),
        "KUBECTL_FAIL": fail,
    }
    r = subprocess.run(["bash"], input=script, env=env, capture_output=True, text=True, timeout=60, check=False)
    return r, state, bin_dir


def _decl(name: str, *fields: str) -> list[str]:
    body = "".join(f'printf "%s\\n" "${f}"; ' for f in fields)
    out = subprocess.run(
        ["bash", "-c", f'source "$1"; {body}', "_", str(COMPONENTS_DIR / name / "component.sh")],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return out.splitlines()


def _stage_backend_env(tmp_path, content=FAKE_LITELLM_ENV, prefix="codeminions-s1-test-", passthrough="1"):
    dotenv = tmp_path / "backend config"
    dotenv.write_text(content)
    state = tmp_path / "state"
    script = """
set -euo pipefail
source "$1"
source "$2"
platform_sync() {
  mkdir -p "$FAKE_STATE/src"
  cp -R "$1" "$FAKE_STATE/src/$2"
}
host_prepare_apply
"""
    env = {
        **os.environ,
        "BACKEND_ENV_FILE": str(dotenv),
        "STAND_USER_PREFIX": prefix,
        "BACKEND_ENV_PASSTHROUGH": passthrough,
        "FAKE_STATE": str(state),
    }
    result = subprocess.run(
        ["bash", "-c", script, "_", str(COMPONENTS_DIR / "backend" / "component.sh"), str(STAND_DIR / "lib/common.sh")],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    return result, state / "src/backend-env"


def test_backend_stages_only_litellm_and_superadmin_values_and_applies_them_from_files(tmp_path):
    r, staged = _stage_backend_env(tmp_path, FAKE_LITELLM_ENV)
    assert r.returncode == 0, r.stderr
    staged_files = {p.name: p.read_text() for p in staged.iterdir() if p.is_file()}
    assert staged_files == {
        "url": LITELLM_DUMMIES["url"],
        "app_key": LITELLM_DUMMIES["app"],
        "proxy_app_key": LITELLM_DUMMIES["proxy"],
        "master_key": LITELLM_DUMMIES["master"],
        "tags": LITELLM_DUMMIES["tags"],
        "superadmin_email": SUPERADMIN_DUMMIES["email"],
        "superadmin_password": SUPERADMIN_DUMMIES["password"],
        "password_min_length": "12",
    }
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in staged.iterdir() if p.is_file())
    assert list((staged / "env").iterdir()) == []
    applied, state, bin_dir = _run_llm(
        tmp_path / "apply",
        "backend",
        BACKEND_COMPONENTS,
        "_be_apply_env_secrets",
        state_files={f"src/backend-env/{key}": value for key, value in staged_files.items()},
    )
    assert applied.returncode == 0, applied.stderr
    assert _from_files(bin_dir) == {
        "url": staged_files["url"],
        "app_key": staged_files["app_key"],
        "proxy_app_key": staged_files["proxy_app_key"],
        "master_key": staged_files["master_key"],
        "tags": staged_files["tags"],
        "email": staged_files["superadmin_email"],
        "password": staged_files["superadmin_password"],
        "min_length": "12",
    }
    assert not (state / "src/backend-env").exists()
    calls = (bin_dir / "kubectl.calls").read_text()
    assert "create secret generic codemie-admin" in calls or "create secret generic" in calls
    visible = r.stdout + r.stderr + applied.stdout + applied.stderr + calls
    assert all(value not in visible for value in (*LITELLM_DUMMIES.values(), *SUPERADMIN_DUMMIES.values()))


def test_backend_passes_the_rest_of_the_dotenv_file_on_except_the_excluded_names(tmp_path):
    extra = (
        "FEATURE_X=on\nexport QUOTED_KEY='two words' # c\n# COMMENTED=1\nBAD-NAME=1\n"
        "PATH=/must/not/pass\nLC_ALL=C\nPYTHONPATH=/x\nAPI_ROOT_PATH=/api\n"
    )
    r, staged = _stage_backend_env(tmp_path, FAKE_LITELLM_ENV + extra)
    assert r.returncode == 0, r.stderr
    assert {p.name: p.read_text() for p in (staged / "env").iterdir()} == {"FEATURE_X": "on", "QUOTED_KEY": "two words"}
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (staged / "env").iterdir())
    assert "2 more settings" in r.stderr and "two words" not in r.stderr + r.stdout
    # the values reach the Secret from files; the stand's own settings do not move into it
    applied, _, bin_dir = _run_llm(
        tmp_path / "apply",
        "backend",
        BACKEND_COMPONENTS,
        "_be_apply_env_secrets",
        state_files={
            **{f"src/backend-env/{p.name}": p.read_text() for p in staged.iterdir() if p.is_file()},
            **{f"src/backend-env/env/{p.name}": p.read_text() for p in (staged / "env").iterdir()},
        },
    )
    assert applied.returncode == 0, applied.stderr
    assert _from_files(bin_dir)["FEATURE_X"] == "on"
    assert "create secret generic backend-env" in (bin_dir / "kubectl.calls").read_text()


def test_backend_passthrough_can_be_switched_off(tmp_path):
    r, staged = _stage_backend_env(tmp_path, FAKE_LITELLM_ENV + "FEATURE_X=on\n", passthrough="0")
    assert r.returncode == 0, r.stderr
    assert list((staged / "env").iterdir()) == []


def test_backend_passes_the_password_minimum_of_the_dotenv_file_on(tmp_path):
    r, staged = _stage_backend_env(tmp_path, FAKE_LITELLM_ENV + "PASSWORD_MIN_LENGTH=8\n")
    assert r.returncode == 0, r.stderr
    assert (staged / "password_min_length").read_text() == "8"
    (tmp_path / "bad").mkdir()
    r, staged = _stage_backend_env(tmp_path / "bad", FAKE_LITELLM_ENV + "PASSWORD_MIN_LENGTH=eight\n")
    assert r.returncode != 0 and "PASSWORD_MIN_LENGTH" in r.stderr
    assert not staged.exists()


def test_backend_rejects_missing_litellm_settings_before_sync(tmp_path):
    r, staged = _stage_backend_env(tmp_path, "LITE_LLM_URL=https://litellm.dummy.example\n")
    assert r.returncode != 0
    assert "LITE_LLM_MASTER_KEY" in r.stderr
    assert not staged.exists()


def test_backend_rejects_a_dotenv_file_without_the_superadmin_before_sync(tmp_path):
    env = "".join(line for line in FAKE_LITELLM_ENV.splitlines(keepends=True) if "SUPERADMIN" not in line)
    r, staged = _stage_backend_env(tmp_path, env)
    assert r.returncode != 0
    assert "SUPERADMIN_EMAIL" in r.stderr and "SUPERADMIN_PASSWORD" in r.stderr
    assert not staged.exists()


def test_backend_requires_stand_user_prefix_for_shared_litellm(tmp_path):
    r, staged = _stage_backend_env(tmp_path, prefix="")
    assert r.returncode != 0
    assert "STAND_USER_PREFIX" in r.stderr
    assert not staged.exists()


# --- backend (task 14) ---

BACKEND_DIR = COMPONENTS_DIR / "backend"
BACKEND_COMPONENTS = "pki substrate gateway sandbox backend"
BACKEND_IMAGE_REF = "localhost:5001/codemie-backend@sha256:" + "c" * 64
GCLOUD_DUMMY = '{"type": "service_account", "private_key": "gcloud-DUMMY-dddd4444"}'
# the env set of $OLD/backend/backend.yaml:86-150, ported as is
PORTED_ENV = {
    "ENV",
    "WORKERS",
    "POSTGRES_PASSWORD",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "RETRIEVAL_BACKEND",
    "IDP_PROVIDER",
    "RATE_LIMIT_LOGIN",
    "SUPERADMIN_EMAIL",
    "SUPERADMIN_PASSWORD",
    "PASSWORD_MIN_LENGTH",
    "JWT_PRIVATE_KEY_PATH",
    "JWT_PUBLIC_KEY_PATH",
    "FEATURE_CODEMINIONS",
    "CODEMINIONS_USER_LIVE_MAX",
    "CODEMINIONS_ORPHAN_DELETE",
    "CODEMINIONS_RETENTION_S",
    "CODEMINIONS_IDLE_S",
    "CODEMINIONS_RECONCILE_INTERVAL_S",
    "CODEMINIONS_SANDBOX_PROVIDER",
    "CODEMINIONS_SUBSTRATE_ENDPOINT",
    "CODEMINIONS_SUBSTRATE_ATESPACE",
    "CODEMINIONS_SUBSTRATE_TEMPLATE",
    "CODEMINIONS_SUBSTRATE_CA_PATH",
    "CODEMINIONS_SUBSTRATE_BUNDLE_PATH",
    "CODEMINIONS_SUBSTRATE_TLS_SERVER_NAME",
    "CODEMINIONS_SUBSTRATE_VERSION",
    "CODEMINIONS_ROUTER_BASE_URL",
    "CODEMINIONS_ROUTER_CA_PATH",
    "CODEMINIONS_ROUTER_BUNDLE_PATH",
    "CODEMINIONS_ROUTER_TLS_SERVER_NAME",
    "CODEMINIONS_GATEWAY_BASE_URL",
    "CODEMINIONS_LLM_BASE_URL",
    "CODEMINIONS_ALLOW_HTTP_EGRESS",
    "LLM_PROXY_ENABLED",
    "LLM_PROXY_BUDGET_CHECK_ENABLED",
    "LLM_PROXY_BUDGET_RECONCILIATION_ENABLED",
    "LITELLM_BUDGET_RESET_RECONCILIATION_ENABLED",
    "LITELLM_SPEND_UPLOADER_ENABLED",
    "LLM_PROXY_MODE",
    "BUDGETS_CONFIG_DIR",
    "LITE_LLM_URL",
    "LITE_LLM_APP_KEY",
    "LITE_LLM_PROXY_APP_KEY",
    "LITE_LLM_MASTER_KEY",
    "LITE_LLM_TAGS_HEADER_VALUE",
    "INTEGRATION_GATEWAY_LISTENER_HOST",
    "INTEGRATION_GATEWAY_LISTENER_PORT",
    "INTEGRATION_GATEWAY_TLS_BUNDLE_PATH",
    "INTEGRATION_GATEWAY_CLIENT_CA_PATH",
    "INTEGRATION_GATEWAY_CALLER_ISSUERS",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
}


def _backend_repo(tmp_path: Path) -> Path:
    """A git checkout with a committed Dockerfile and src, an excluded tests dir and an uncommitted edit."""
    repo = tmp_path / "backend-src"
    (repo / "src").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "Dockerfile").write_text("FROM scratch\n")
    (repo / "src" / "app.py").write_text("committed\n")
    (repo / "tests" / "test_x.py").write_text("x\n")
    git = ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-C", str(repo)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    (repo / "src" / "app.py").write_text("uncommitted\n")
    return repo


def _backend_env(tmp_path: Path, source: str = "wheel") -> dict[str, str]:
    """BACKEND_SRC/REF = this repository at HEAD and one enterprise source; never the developer's real cache."""
    cache = tmp_path / "empty-poetry-cache"
    cache.mkdir(parents=True, exist_ok=True)
    env = {"BACKEND_SRC": str(STAND_DIR.parents[1]), "BACKEND_REF": "HEAD", "POETRY_CACHE_DIR": str(cache)}
    if source == "wheel":
        wheel = tmp_path / "codemie_enterprise-9.9.9-py3-none-any.whl"
        wheel.write_text("not a real wheel\n")
        env["CODEMIE_ENTERPRISE_WHEEL"] = str(wheel)
    elif source == "gcloud":
        creds = tmp_path / "gcloud-creds.json"
        creds.write_text(GCLOUD_DUMMY)
        env["GOOGLE_APPLICATION_CREDENTIALS"] = str(creds)
    return env


def _backend_print(tmp_path: Path, extra_env: dict[str, str] | None = None):
    return _stand_print(tmp_path, "backend", BACKEND_COMPONENTS, extra_env)


def _backend_run(
    tmp_path: Path, snippet: str, extra_env: dict[str, str] | None = None, state_files: dict[str, str] | None = None
):
    """Run the printed apply script of backend with `snippet` instead of c_apply; kubectl records, docker stubbed."""
    files = {"BACKEND_IMAGE": BACKEND_IMAGE_REF + "\n", **(state_files or {})}
    env = extra_env if extra_env is not None else _backend_env(tmp_path)
    r, state, bin_dir = _run_llm(tmp_path, "backend", BACKEND_COMPONENTS, snippet, env, files)
    return r, state, bin_dir


def _env_of(rendered: str) -> dict[str, str]:
    """`- {name: X, value: Y}` and `- name: X` / `value: Y` items of the rendered manifest."""
    out = {}
    for m in re.finditer(r"-\s*\{name:\s*(\w+),\s*(value|valueFrom):\s*(.*)\}\s*$", rendered, re.M):
        out[m.group(1)] = m.group(3).strip().strip('"') if m.group(2) == "value" else "<from>"
    for m in re.finditer(r"^\s*-\s*name:\s*(\w+)\s*\n\s*value:\s*(.*)$", rendered, re.M):
        out[m.group(1)] = m.group(2).strip().strip("'")
    return out


def test_backend_declaration():
    kind, needs, archives, files = _decl("backend", "KIND", "NEEDS", "SYNC_ARCHIVES", "SYNC_FILES")
    inputs = " ".join(_decl("backend", "INPUTS"))
    assert kind == "cluster"
    assert sorted(needs.split()) == ["gateway", "pki", "substrate"]
    assert {"BACKEND_SRC", "BACKEND_REF", "STAND_WORKERS"} <= set(inputs.split())
    assert archives.split(":")[:2] == ["BACKEND_SRC", "BACKEND_REF"]
    assert files.split() == ["ENTERPRISE_FILE?"]


def test_backend_ships_its_files():
    for rel in ["base.Dockerfile", "budgets-config.yaml", "manifests/backend.yaml", "manifests/postgres.yaml"]:
        assert (BACKEND_DIR / rel).is_file(), rel
    assert "3.12.12-slim-trixie" in (BACKEND_DIR / "base.Dockerfile").read_text()
    assert "predefined_budgets" in (BACKEND_DIR / "budgets-config.yaml").read_text()


def test_backend_manifest_sets_the_ported_env_with_live_max_from_the_pool(tmp_path):
    r, _, _ = _backend_run(tmp_path, "_be_manifest sha")
    assert r.returncode == 0, r.stderr
    env = _env_of(r.stdout)
    assert set(env) == PORTED_ENV
    assert env["CODEMINIONS_USER_LIVE_MAX"] == "2"  # STAND_WORKERS=3 minus one (RUN-2)
    assert env["FEATURE_CODEMINIONS"] == "true"
    assert env["INTEGRATION_GATEWAY_LISTENER_PORT"] == "8443"
    assert env["CODEMINIONS_GATEWAY_BASE_URL"] == "http://integrations.agentgateway-system.svc.cluster.local:8080"
    assert env["CODEMINIONS_LLM_BASE_URL"] == "http://integrations.agentgateway-system.svc.cluster.local:8081/llm"
    assert f"image: {BACKEND_IMAGE_REF}" in r.stdout
    assert "${" not in r.stdout


def test_backend_manifest_follows_the_pool_size_and_the_names(tmp_path):
    env = {**_backend_env(tmp_path), "STAND_WORKERS": "5", "BACKEND_E5_PORT": "9443", "BACKEND_SERVICE_PORT": "9080"}
    r, _, _ = _backend_run(tmp_path, "_be_manifest sha", env)
    assert r.returncode == 0, r.stderr
    values = _env_of(r.stdout)
    assert values["CODEMINIONS_USER_LIVE_MAX"] == "4"
    assert values["INTEGRATION_GATEWAY_LISTENER_PORT"] == "9443"
    assert re.search(r"\{name: http, port: 9080, targetPort: http\}", r.stdout), r.stdout
    assert re.search(r"\{name: e5, port: 9443, targetPort: 9443\}", r.stdout), r.stdout


def test_backend_live_max_is_at_least_one(tmp_path):
    r, _, _ = _backend_run(tmp_path, "_be_manifest sha", {**_backend_env(tmp_path), "STAND_WORKERS": "1"})
    assert r.returncode == 0, r.stderr
    assert _env_of(r.stdout)["CODEMINIONS_USER_LIVE_MAX"] == "1"


def test_backend_manifest_env_names_at_the_default_ref_are_all_read():
    # The doctor checks every env name of the manifest against the default BACKEND_REF: each one must be read there.
    repo = STAND_DIR.parents[1]
    refs = [
        r
        for r in ("main", "origin/main")
        if subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", f"{r}^{{commit}}"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    ]
    if not refs:
        pytest.skip("neither main nor origin/main is a local ref")
    ref = refs[0]
    script = (
        'set -euo pipefail; STAND_ROOT="$1"; source "$1/lib/common.sh"; source "$1/lib/doctor.sh"; '
        '_doc_check_backend_env "$2" "$3"'
    )
    r = subprocess.run(
        ["bash", "-c", script, "_", str(STAND_DIR), str(repo), ref], capture_output=True, text=True, check=False
    )
    problems = [x for x in r.stdout.splitlines() if x.startswith("problem:")]
    assert not problems, r.stdout + r.stderr


def test_backend_print_ships_a_git_archive_of_the_backend_ref(tmp_path):
    r, _ = _backend_print(tmp_path, _backend_env(tmp_path))
    head = subprocess.run(
        ["git", "-C", str(STAND_DIR.parents[1]), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    line = next(x for x in r.stdout.splitlines() if "git -C" in x and "archive" in x)
    assert str(STAND_DIR.parents[1]) in line and head in line and "archive-BACKEND_SRC" in line


def test_backend_print_ships_the_wheel_doctor_found(tmp_path):
    env = _backend_env(tmp_path, "wheel")
    r, script = _backend_print(tmp_path, env)
    assert "file-ENTERPRISE_FILE" in r.stdout
    assert "export ENTERPRISE_SOURCE=wheel" in script
    assert "export ENTERPRISE_WHEEL_NAME=codemie_enterprise-9.9.9-py3-none-any.whl" in script


def test_backend_print_ships_google_credentials_as_a_file_never_its_content(tmp_path):
    env = _backend_env(tmp_path, "gcloud")
    r, script = _backend_print(tmp_path, env)
    assert "file-ENTERPRISE_FILE" in r.stdout
    assert "export ENTERPRISE_SOURCE=gcloud" in script
    assert "gcloud-DUMMY" not in r.output


def _docker_recorder(bin_dir: Path) -> None:
    path = bin_dir / "docker"
    path.write_text(
        "#!/usr/bin/env bash\n"
        'd="$(dirname "$0")"\n'
        "printf '%s\\n' \"$*\" >>\"$d/docker.calls\"\n"
        'prev=; for a in "$@"; do [ "$prev" = --iidfile ] && printf "sha256:%064d" 7 >"$a"; prev=$a; done\n'
        'for a in "$@"; do case "$a" in */wheel-ctx|*/wheel-ctx/) ls "$a" >>"$d/wheel-ctx.ls"; '
        'cat "$a/Dockerfile" >>"$d/wheel-ctx.ls";; esac; done\n'
        "exit 0\n"
    )
    path.chmod(0o755)


def _backend_build(tmp_path: Path, source: str) -> tuple[subprocess.CompletedProcess, Path, list[str]]:
    env = _backend_env(tmp_path, source)
    _, script = _backend_print(tmp_path / "print", env)
    script = script.rstrip()[: -len("c_apply\n}")] + "_be_build_images\n}\n"
    state = tmp_path / "state"
    shutil.copytree(BACKEND_DIR, state / "src" / "component-backend")
    archive = state / "src" / "archive-BACKEND_SRC"
    archive.mkdir(parents=True)
    (archive / "Dockerfile").write_text("FROM scratch\n")
    secret = state / "src" / "file-ENTERPRISE_FILE" / "file"
    secret.parent.mkdir(parents=True)
    secret.write_text(GCLOUD_DUMMY if source == "gcloud" else "wheel bytes\n")
    bin_dir = _recorder(tmp_path / "bin")
    _docker_recorder(bin_dir)
    run_env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "STAND_STATE_DIR": str(state),
        "CLUSTER_ARCH": "arm64",
        "REGISTRY": "localhost:5001",
    }
    r = subprocess.run(["bash"], input=script, env=run_env, capture_output=True, text=True, timeout=60, check=False)
    calls = (bin_dir / "docker.calls").read_text().splitlines() if (bin_dir / "docker.calls").exists() else []
    return r, bin_dir, calls


def test_backend_builds_arm_base_images_then_the_backend_from_the_archive_with_the_gcloud_secret(tmp_path):
    r, _, calls = _backend_build(tmp_path, "gcloud")
    assert r.returncode == 0, r.stderr
    builds = [c for c in calls if c.startswith("build")]
    assert len(builds) == 3, calls
    for t, call in zip(["builder", "runtime"], builds[:2]):
        assert "--platform linux/arm64" in call and f"--target {t}" in call and "base.Dockerfile" in call
        assert f"codemie/codemie-base-python:3.12.12-stand-debian-{t}" in call
    backend = builds[2]
    assert backend.endswith("src/archive-BACKEND_SRC")
    assert "--build-arg PYTHON_VERSION=3.12.12-stand" in backend
    assert "--build-arg INSTALL_ENTERPRISE=true" in backend
    assert "--secret id=google_credentials,src=" in backend and "file-ENTERPRISE_FILE/file" in backend
    assert "gcloud-DUMMY" not in r.stdout + r.stderr + "\n".join(calls)


def test_backend_builds_without_enterprise_then_adds_the_wheel_as_a_layer(tmp_path):
    r, bin_dir, calls = _backend_build(tmp_path, "wheel")
    assert r.returncode == 0, r.stderr
    builds = [c for c in calls if c.startswith("build")]
    assert len(builds) == 4, calls
    assert "--build-arg INSTALL_ENTERPRISE=false" in builds[2]
    assert "--secret" not in builds[2]
    listing = (bin_dir / "wheel-ctx.ls").read_text()
    assert "codemie_enterprise-9.9.9-py3-none-any.whl" in listing
    assert "pip install" in listing
    # BuildKit resolves "FROM sha256:<id>" on docker.io, so the wheel layer names the first build by a local tag.
    assert "-t codemie-local-stand/backend-pre-enterprise:build" in builds[2]
    assert "FROM codemie-local-stand/backend-pre-enterprise:build" in listing
    assert "FROM sha256:" not in listing


def test_backend_build_without_an_enterprise_source_says_to_run_doctor(tmp_path):
    env = _backend_env(tmp_path, "none")
    _, script = _backend_print(tmp_path / "print", env)
    assert "export ENTERPRISE_SOURCE=none" in script
    script = script.rstrip()[: -len("c_apply\n}")] + "_be_build_images\n}\n"
    state = tmp_path / "state"
    (state / "src" / "archive-BACKEND_SRC").mkdir(parents=True)
    (state / "src" / "archive-BACKEND_SRC" / "Dockerfile").write_text("FROM scratch\n")
    shutil.copytree(BACKEND_DIR, state / "src" / "component-backend")
    bin_dir = _recorder(tmp_path / "bin")
    _docker_recorder(bin_dir)
    r = subprocess.run(
        ["bash"],
        input=script,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "STAND_STATE_DIR": str(state),
            "CLUSTER_ARCH": "arm64",
            "REGISTRY": "localhost:5001",
            "HOME": str(tmp_path),
        },
    )
    assert r.returncode != 0
    assert "codeminion-stand doctor" in r.stderr


def test_backend_delete_deletes_actors_before_the_access_policy(tmp_path):
    actors = (
        '{"metadata": {"uid": "tpl-uid"}, '  # the template object's uid, answered to the same kubectl call
        '"actors": [{"metadata": {"name": "sess-1"}, "actorTemplate": {"name": "session-host"}}]}'
    )
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "kubectl.out").write_text(actors)  # every kubectl call prints the actor list
    # the recorder lists the actor forever: no wait for it to go
    r, _, bin_dir = _backend_run(tmp_path, "c_delete", {**_backend_env(tmp_path), "BACKEND_DELETE_TIMEOUT": "0"})
    assert r.returncode == 0, r.stderr
    calls = (bin_dir / "kubectl.calls").read_text().splitlines()
    actor = next(i for i, c in enumerate(calls) if c.startswith("ate delete actor "))
    policy = next(i for i, c in enumerate(calls) if c.startswith("ate delete access-policy"))
    stop = next(i for i, c in enumerate(calls) if "scale" in c and "--replicas=0" in c)
    assert stop < actor < policy
    assert "sess-1" in calls[actor]
    assert not any(re.search(r"delete (ns|namespace|pvc|persistentvolumeclaim)\b", c) for c in calls)


def test_backend_delete_keeps_every_actor_when_the_template_uid_is_unknown(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "kubectl.out").write_text("{}")  # no template uid, no actors
    r, _, bin_dir = _backend_run(tmp_path, "c_delete", _backend_env(tmp_path))
    assert r.returncode == 0, r.stderr
    assert "template uid is unknown" in r.stderr
    calls = (bin_dir / "kubectl.calls").read_text().splitlines()
    assert not any(c.startswith("ate delete actor ") for c in calls)
    assert any(c.startswith("ate delete access-policy") for c in calls)


def test_backend_logs_name_the_backend_and_postgres(tmp_path):
    r, _, _ = _backend_run(tmp_path, "c_logs")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split("\n")[:2] == ["codemie deploy/codemie-backend", "codemie deploy/postgres"]


def test_backend_apply_script_is_valid_bash(tmp_path):
    _, script = _backend_print(tmp_path, _backend_env(tmp_path))
    r = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr


def test_backend_applies_after_its_needs(tmp_path):
    _backend_print(tmp_path, _backend_env(tmp_path))
    r = run_stand(
        ["--print", "up"],
        tmp_path,
        env={"STAND_PROFILES_DIR": str(tmp_path / "profiles"), "STAND_PROFILE": "llm-only", **_backend_env(tmp_path)},
    )
    assert r.returncode == 0, r.output
    order = [line.split()[-1] for line in r.stdout.splitlines() if line.startswith("would apply ")]
    assert order.index("backend") > max(order.index(c) for c in ["pki", "substrate", "gateway"])


# --- SYNC_ARCHIVES: committed content of a source ref, never the working tree ---


def test_sync_archives_ships_the_committed_tree_without_excluded_dirs(tmp_path):
    fake = tmp_path / "fake-platform.sh"
    fake.write_text(
        'platform_sync() { mkdir -p "$FAKE_STATE/src"; rm -rf "$FAKE_STATE/src/$2"; '
        'cp -R "$1" "$FAKE_STATE/src/$2"; }\n'
    )
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "be.env").write_text(f': "${{STAND_COMPONENTS:={BACKEND_COMPONENTS}}}"\n')
    repo = _backend_repo(tmp_path)
    fake_state = tmp_path / "fake-state"
    env = {
        "STAND_PROFILES_DIR": str(profiles),
        "STAND_PROFILE": "be",
        "STAND_PLATFORM_FILE": str(fake),
        "FAKE_STATE": str(fake_state),
        "BACKEND_SRC": str(repo),
        "BACKEND_REF": "HEAD",
        "POETRY_CACHE_DIR": str(tmp_path / "nocache"),
    }
    r = run_stand(["__platform", "component_sync", "backend"], tmp_path, env=env)
    assert r.returncode == 0, r.output
    archive = fake_state / "src" / "archive-BACKEND_SRC"
    assert (archive / "src" / "app.py").read_text() == "committed\n"
    assert (archive / "Dockerfile").is_file()
    assert not (archive / "tests").exists()
    assert not (archive / ".git").exists()
    assert not (fake_state / "src" / "file-ENTERPRISE_FILE").exists()  # optional, no source found


# --- ui (host): a Vite dev server proxying /api to the backend forward ---

UI_START = "--- apply script of ui ---"
UI_END = "--- end of apply script of ui ---"
UI_STUB_NPX = r"""#!/usr/bin/env bash
{
  printf 'args=%s\n' "$*"
  printf 'cwd=%s\n' "$PWD"
  printf 'proxy=%s\n' "${VITE_DEV_PROXY_TARGET-unset}"
  printf 'mock=%s\n' "${VITE_CODEMINIONS_MOCK-unset}"
} >"$UI_STUB_DIR/npx.record"
exec sleep 120
"""
UI_STUB_NPM = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$UI_STUB_DIR/npm.calls"
[ "$1" = ci ] && mkdir -p node_modules
exit 0
"""


def _ui_repo(tmp_path):
    repo = tmp_path / "ui-src"
    repo.mkdir()
    (repo / "package.json").write_text('{"name": "ui"}\n')
    (repo / "package-lock.json").write_text('{"lock": 1}\n')
    git = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "ui"], check=True)
    return repo


class _Ui:
    def __init__(self, tmp_path, mode="in-place", curl_exit=0):
        self.tmp = tmp_path
        self.repo = _ui_repo(tmp_path)
        self.bin = tmp_path / "uibin"
        self.bin.mkdir()
        self.stub = tmp_path / "uistub"
        self.stub.mkdir()
        self.home = tmp_path / "stand-home"
        for name, body in (("npx", UI_STUB_NPX), ("npm", UI_STUB_NPM)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        (self.bin / "curl").write_text(f"#!/usr/bin/env bash\nexit {curl_exit}\n")
        (self.bin / "curl").chmod(0o755)
        self.env = {
            "STAND_HOME": str(self.home),
            "UI_SRC": str(self.repo),
            "UI_REF": "HEAD",
            "UI_MODE": mode,
            "UI_PORT": "25999",
            "BACKEND_PORT": "28999",
            "UI_STUB_DIR": str(self.stub),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(tmp_path / "home"),
        }

    def script(self, snippet):
        r = run_stand(["--print", "up", "ui"], self.tmp / "print", env=self.env)
        assert r.returncode == 0, r.output
        body = r.stdout.split(UI_START + "\n", 1)[1].split(UI_END, 1)[0].rstrip()
        assert body.endswith("c_apply\n}"), body[-200:]
        return body[: -len("c_apply\n}")] + snippet + "\n}\n"

    def run(self, snippet="c_apply"):
        return subprocess.run(
            ["bash", "-c", self.script(snippet)],
            env={**self.env, "LANG": "C"},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def record(self):
        return dict(line.split("=", 1) for line in (self.stub / "npx.record").read_text().splitlines())

    def pid(self):
        return int((self.home / "pids" / "ui.pid").read_text())

    def stop(self):
        f = self.home / "pids" / "ui.pid"
        if f.exists():
            subprocess.run(
                ["bash", "-c", f'pkill -P {f.read_text().strip()}; kill {f.read_text().strip()}'],
                check=False,
                capture_output=True,
            )


def _alive(pid):
    if subprocess.run(["kill", "-0", str(pid)], capture_output=True, check=False).returncode != 0:
        return False
    return not _zombie(pid)


def _zombie(pid):
    # a process that died but was not reaped (a container without an init) still answers kill -0
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        try:
            state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
            ).stdout.strip()[:1]
        except OSError:
            return False
    return state == "Z"


def _wait_gone(pid, seconds=10):
    import time

    deadline = time.time() + seconds
    while time.time() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return not _alive(pid)


def _wait_record(ui):
    import time

    for _ in range(100):
        if (ui.stub / "npx.record").exists():
            return
        time.sleep(0.05)
    raise AssertionError("the stub npx did not start")


def test_ui_declaration():
    r = subprocess.run(
        ["bash", "-c", 'source "$1"; printf "%s|%s" "$KIND" "$NEEDS"', "_", str(COMPONENTS_DIR / "ui/component.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.stdout == "host|backend", r


def test_ui_never_mentions_a_dotenv_file():
    text = (COMPONENTS_DIR / "ui" / "component.sh").read_text()
    assert not re.search(r"(^|[^A-Za-z_])\.env\b", text)


def test_ui_starts_vite_detached_with_the_proxy_environment(tmp_path):
    ui = _Ui(tmp_path)
    try:
        r = ui.run()
        assert r.returncode == 0, r.stdout + r.stderr
        _wait_record(ui)
        rec = ui.record()
        assert rec["args"] == "--no-install vite --host 127.0.0.1 --port 25999 --strictPort"
        assert rec["proxy"] == "http://127.0.0.1:28999"
        assert rec["mock"] == "false"
        assert Path(rec["cwd"]).resolve() == ui.repo.resolve()
        assert _alive(ui.pid())  # survives the script that started it
        assert (ui.stub / "npm.calls").read_text().splitlines() == ["ci"]
        assert (ui.home / "logs" / "ui.log").exists()
    finally:
        ui.stop()


def test_ui_npm_ci_only_when_node_modules_missing_or_lockfile_changed(tmp_path):
    ui = _Ui(tmp_path)
    try:
        assert ui.run().returncode == 0
        assert ui.run().returncode == 0
        calls = lambda: (ui.stub / "npm.calls").read_text().splitlines()  # noqa: E731
        assert calls() == ["ci"]
        (ui.repo / "package-lock.json").write_text('{"lock": 2}\n')
        assert ui.run().returncode == 0
        assert calls() == ["ci", "ci"]
        shutil.rmtree(ui.repo / "node_modules")
        assert ui.run().returncode == 0
        assert calls() == ["ci", "ci", "ci"]
    finally:
        ui.stop()


def test_ui_worktree_mode_uses_a_detached_worktree_and_delete_removes_it(tmp_path):
    ui = _Ui(tmp_path, mode="worktree")
    wt = ui.home / "ui-worktree"
    try:
        assert ui.run().returncode == 0
        assert ui.run().returncode == 0  # idempotent
        _wait_record(ui)
        assert Path(ui.record()["cwd"]).resolve() == wt.resolve()
        listing = subprocess.run(
            ["git", "-C", str(ui.repo), "worktree", "list", "--porcelain"], capture_output=True, text=True, check=True
        ).stdout
        assert str(wt.resolve()) in listing and "detached" in listing
        pid = ui.pid()
        r = ui.run("c_delete")
        assert r.returncode == 0, r.stdout + r.stderr
        assert not wt.exists()
        assert not (ui.home / "pids" / "ui.pid").exists()
        assert _wait_gone(pid)
        assert (ui.repo / "package.json").exists()
    finally:
        ui.stop()


def test_ui_ready_needs_a_live_pid_and_an_answer(tmp_path):
    ui = _Ui(tmp_path)
    try:
        assert ui.run("c_ready").returncode != 0  # no pid file
        assert ui.run().returncode == 0
        assert ui.run("c_ready").returncode == 0
        (ui.bin / "curl").write_text("#!/usr/bin/env bash\nexit 7\n")
        assert ui.run("c_ready").returncode != 0  # no answer
    finally:
        ui.stop()


# --- gitlab (task 17) ---

GL_TODAY = "2026-12-08"
GL_EXPIRES = "2027-01-07"  # GL_TODAY + the default 30 days

# a kubectl that plays GitLab: records argv and stdin, answers the probes, and keeps its state in files next to it
GL_KUBECTL = r"""#!/usr/bin/env bash
d="$(dirname "$0")"
n=$(($(cat "$d/n" 2>/dev/null || echo 0) + 1))
echo "$n" >"$d/n"
printf '%s\n' "$*" >>"$d/kubectl.calls"
cat >"$d/stdin.$n" || true
for a in "$@"; do
  case "$a" in
    --from-file=*=*) kv=${a#--from-file=}; printf '%s=%s\n' "${kv%%=*}" "$(cat "${kv#*=}")" >>"$d/fromfile.$n" ;;
  esac
done
all="$*"
case "$all" in
  *"get deploy gitlab"*) [ -f "$d/annotation" ] && cat "$d/annotation"; exit 0 ;;
  *"get httproute"*) exit 0 ;;
  *"get svc"*) printf 'gw-proxy'; exit 0 ;;
  *"gitlab-rails runner"*) touch "$d/pat.valid"; exit 0 ;;
  *" exec "*)
    case "$all" in
      *"/-/readiness"*) printf 200 ;;
      *personal_access_tokens/self*)
        if [ -f "$d/pat.valid" ]; then printf '{"expires_at":"%s","revoked":false,"active":true}' "${GL_EXPIRES:-2027-01-07}"
        else printf '{"message":"401 Unauthorized"}'; fi ;;
      *"-X POST"*) u=$(printf '%s' "$all" | sed -n 's/.*-d username=\([a-z]*\).*/\1/p'); touch "$d/user.$u"; printf 201 ;;
      *"users?username="*)
        u=${all##*username=}; u=${u%% *}
        if [ -f "$d/user.$u" ]; then printf '[{"username":"%s"}]' "$u"; else printf '[]'; fi ;;
    esac
    exit 0 ;;
esac
exit 0
"""


def _gl_bins(tmp_path: Path, registry_has_tag: bool = True) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / "kubectl").write_text(GL_KUBECTL)
    (bin_dir / "docker").write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >>"$(dirname "$0")/docker.calls"\n')
    tags = '{"tags":["19.4.5-ce.0"]}' if registry_has_tag else '{"tags":[]}'
    (bin_dir / "curl").write_text(
        '#!/usr/bin/env bash\ncase "$*" in\n'
        f"  *tags/list*) printf '%s' '{tags}' ;;\n"
        "  *-w*) printf 200 ;;\nesac\nexit 0\n"
    )
    (bin_dir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return bin_dir


def _gl_run(
    tmp_path: Path,
    snippet: str,
    registry_has_tag: bool = True,
    state_files: dict[str, str] | None = None,
    env_extra: dict[str, str] | None = None,
    bin_files: dict[str, str] | None = None,
):
    """Run the printed apply script of gitlab on the host with `snippet` instead of c_apply and a GitLab-playing kubectl."""
    _, script = _stand_print(tmp_path / "print", "gitlab", "pki gateway gitlab", {"REGISTRY": "localhost:5001"})
    assert script.rstrip().endswith("c_apply\n}"), script[-200:]
    script = script.rstrip()[: -len("c_apply\n}")] + snippet + "\n}\n"
    state = tmp_path / "state"
    shutil.copytree(COMPONENTS_DIR / "gitlab", state / "src" / "component-gitlab", dirs_exist_ok=True)
    for rel, text in (state_files or {}).items():
        f = state / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    bin_dir = _gl_bins(tmp_path, registry_has_tag)
    for name, text in (bin_files or {}).items():
        (bin_dir / name).write_text(text)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(tmp_path),
        "STAND_STATE_DIR": str(state),
        "REGISTRY": "localhost:5001",
        "STAND_TODAY": GL_TODAY,
        **(env_extra or {}),
    }
    r = subprocess.run(["bash"], input=script, env=env, capture_output=True, text=True, timeout=120, check=False)
    return r, state, bin_dir


def _gl_secret_files(state: Path) -> dict[str, str]:
    return {p.name: p.read_text() for p in (state / "secrets").glob("gitlab-*") if p.suffix != ".days"}


def test_gitlab_declaration():
    kind, needs = _decl("gitlab", "KIND", "NEEDS")
    assert (kind, needs) == ("cluster", "pki gateway")
    assert (COMPONENTS_DIR / "gitlab" / "manifests" / "gitlab.yaml").is_file()


def test_gitlab_is_in_the_with_gitlab_profile_in_needs_order_and_not_in_the_default(tmp_path):
    r = run_stand(["--print", "up"], tmp_path, env={"STAND_PROFILE": "with-gitlab", "UI_SRC": str(tmp_path)})
    assert r.returncode == 0, r.output
    order = [line.split()[-1] for line in r.stdout.splitlines() if line.startswith("would apply ")]
    assert "gitlab" in order
    assert order.index("pki") < order.index("gateway") < order.index("gitlab")
    r = run_stand(["--print", "up"], tmp_path / "d", env={"UI_SRC": str(tmp_path)})
    assert r.returncode == 0, r.output
    assert "gitlab" not in [line.split()[-1] for line in r.stdout.splitlines() if line.startswith("would apply ")]


def test_gitlab_apply_script_is_valid_bash_and_has_no_literal_secret_or_token_argument(tmp_path):
    _, script = _stand_print(tmp_path, "gitlab", "pki gateway gitlab", {"REGISTRY": "localhost:5001"})
    r = subprocess.run(["bash", "-n"], input=script, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    assert "--from-literal" not in script
    assert not re.search(r"glpat-[0-9a-f]{8}", script)


def test_gitlab_manifest_renders_with_the_shared_names(tmp_path):
    _, state, _ = _gl_run(
        tmp_path,
        'render_manifest "$COMPONENT_DIR/manifests/gitlab.yaml" >"$STAND_STATE_DIR/out.yaml"',
        env_extra={"SECRET_SHA256": "x"},
    )
    out = (state / "out.yaml").read_text() if (state / "out.yaml").exists() else ""
    assert "image: localhost:5001/gitlab-ce:19.4.5-ce.0" in out
    assert "sectionName: operator" in out and "name: integrations" in out and "namespace: agentgateway-system" in out
    assert "namespace: gitlab" in out


def test_gitlab_apply_keeps_every_secret_out_of_argv_output_and_scripts(tmp_path):
    r, state, bin_dir = _gl_run(tmp_path, "c_apply")
    assert r.returncode == 0, r.stderr
    files = _gl_secret_files(state)
    root, pat = files["gitlab-root.password"], files["gitlab-pat.token"]
    assert re.fullmatch(r"[0-9a-f]{40}", root) and re.fullmatch(r"glpat-[0-9a-f]{32}", pat)
    for name in ("gitlab-root.password", "gitlab-pat.token"):
        assert stat.S_IMODE((state / "secrets" / name).stat().st_mode) == 0o600
    assert stat.S_IMODE((state / "secrets").stat().st_mode) == 0o700
    calls = (bin_dir / "kubectl.calls").read_text()
    assert pat not in calls and root not in calls and "--from-literal" not in calls
    assert pat not in r.stdout + r.stderr and root not in r.stdout + r.stderr
    assert re.search(r"[0-9a-f]{9,}", re.sub(r"sha256:[0-9a-f]+", "", r.stdout + r.stderr)) is None
    stdin_with_pat = [p for p in bin_dir.glob("stdin.*") if pat in p.read_text()]
    assert stdin_with_pat, "the PAT must reach GitLab on the standard input"
    assert any("gitlab-rails runner" in line for line in calls.splitlines())
    # the omnibus Secret is built from a file whose content has the expanded root password, the value is not an argument
    omnibus = [f.read_text() for f in bin_dir.glob("fromfile.*") if f.read_text().startswith("config=")]
    assert omnibus and f"initial_root_password'] = '{root}'" in omnibus[0]


def test_gitlab_apply_creates_alice_and_bob_and_mirrors_the_image_when_the_registry_lacks_it(tmp_path):
    r, state, bin_dir = _gl_run(tmp_path, "c_apply", registry_has_tag=False)
    assert r.returncode == 0, r.stderr
    docker = (bin_dir / "docker.calls").read_text().splitlines()
    assert docker == [
        "pull gitlab/gitlab-ce:19.4.5-ce.0",
        "tag gitlab/gitlab-ce:19.4.5-ce.0 localhost:5001/gitlab-ce:19.4.5-ce.0",
        "push localhost:5001/gitlab-ce:19.4.5-ce.0",
    ]
    assert (bin_dir / "user.alice").exists() and (bin_dir / "user.bob").exists()
    assert (state / "secrets" / "gitlab-pat.days").read_text().strip() == "30"
    calls = (bin_dir / "kubectl.calls").read_text()
    assert "apply -f -" in calls or "apply --server-side" in calls


def test_gitlab_apply_does_not_mirror_a_present_image_and_keeps_secrets_generated_once(tmp_path):
    state_files = {
        "secrets/gitlab-root.password": "a" * 40,
        "secrets/gitlab-pat.token": "glpat-" + "b" * 32,
        "secrets/gitlab-pat.days": "30\n",
    }
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "pat.valid").write_text("")
    r, state, bin_dir = _gl_run(tmp_path, "c_apply", state_files=state_files)
    assert r.returncode == 0, r.stderr
    assert not (bin_dir / "docker.calls").exists()
    files = _gl_secret_files(state)
    assert files["gitlab-root.password"] == "a" * 40 and files["gitlab-pat.token"] == "glpat-" + "b" * 32  # kept
    assert not any("gitlab-rails runner" in line for line in (bin_dir / "kubectl.calls").read_text().splitlines())


def test_gitlab_apply_renews_a_pat_whose_lifetime_setting_changed(tmp_path):
    state_files = {
        "secrets/gitlab-root.password": "a" * 40,
        "secrets/gitlab-pat.token": "glpat-" + "b" * 32,
        "secrets/gitlab-pat.days": "7\n",
    }
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "pat.valid").write_text("")
    r, state, bin_dir = _gl_run(tmp_path, "c_apply", state_files=state_files)
    assert r.returncode == 0, r.stderr
    assert any("gitlab-rails runner" in line for line in (bin_dir / "kubectl.calls").read_text().splitlines())
    assert _gl_secret_files(state)["gitlab-pat.token"] != "glpat-" + "b" * 32


@pytest.mark.parametrize(
    ("args", "want"),
    [
        ("none false 2026-12-08 30", "renew"),
        ("2027-01-07 true 2026-12-08 30", "renew"),
        ("2026-12-08 false 2026-12-08 30", "renew"),
        ("2027-06-01 false 2026-12-08 30", "renew"),
        ("2027-01-07 false 2026-12-08 30", "keep"),
        ("2027-01-07 false 2026-12-08 30 7", "renew"),
        ("2027-01-07 false 2026-12-08 30 30", "keep"),
    ],
)
def test_gitlab_pat_action(tmp_path, args, want):
    _, state, _ = _gl_run(tmp_path, f'pat_action {args} >"$STAND_STATE_DIR/out"')
    assert (state / "out").read_text().strip() == want


def test_gitlab_date_add(tmp_path):
    _, state, _ = _gl_run(
        tmp_path, 'gl_date_add 2026-12-08 30 >"$STAND_STATE_DIR/out"; gl_date_add 2027-02-27 2 >>"$STAND_STATE_DIR/out"'
    )
    assert (state / "out").read_text().split() == ["2027-01-07", "2027-03-01"]


def _gl_ready_state(tmp_path: Path, annotation: str | None, pat_valid: bool = True, users: bool = True):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if annotation is not None:
        (bin_dir / "annotation").write_text(annotation)
    if pat_valid:
        (bin_dir / "pat.valid").write_text("")
    if users:
        (bin_dir / "user.alice").write_text("")
        (bin_dir / "user.bob").write_text("")


def _gl_omnibus_fp(tmp_path: Path) -> str:
    """The fingerprint the component puts on the pod: asked of the component itself."""
    _, state, _ = _gl_run(
        tmp_path / "fp", '_gl_omnibus_fp >"$STAND_STATE_DIR/fp"', state_files={"secrets/gitlab-root.password": "a" * 40}
    )
    fp = (state / "fp").read_text().strip()
    assert re.fullmatch(r"[0-9a-f]{8}", fp), fp
    return fp


GL_STATE = {
    "secrets/gitlab-root.password": "a" * 40,
    "secrets/gitlab-pat.token": "glpat-" + "b" * 32,
    "secrets/gitlab-pat.days": "30\n",
}


def test_gitlab_ready_only_with_this_secret_a_valid_pat_and_both_users(tmp_path):
    fp = _gl_omnibus_fp(tmp_path)
    _gl_ready_state(tmp_path / "ok", fp)
    assert _gl_run(tmp_path / "ok", "c_ready", state_files=GL_STATE)[0].returncode == 0
    _gl_ready_state(tmp_path / "old-secret", "deadbeef")
    assert _gl_run(tmp_path / "old-secret", "c_ready", state_files=GL_STATE)[0].returncode != 0
    _gl_ready_state(tmp_path / "no-pat", fp, pat_valid=False)
    assert _gl_run(tmp_path / "no-pat", "c_ready", state_files=GL_STATE)[0].returncode != 0
    _gl_ready_state(tmp_path / "no-users", fp, users=False)
    assert _gl_run(tmp_path / "no-users", "c_ready", state_files=GL_STATE)[0].returncode != 0
    _gl_ready_state(tmp_path / "no-token-file", fp)
    assert (
        _gl_run(tmp_path / "no-token-file", "c_ready", state_files={"secrets/gitlab-root.password": "a" * 40})[
            0
        ].returncode
        != 0
    )


def test_gitlab_delete_and_logs(tmp_path):
    r, state, bin_dir = _gl_run(tmp_path / "del", "c_delete", state_files=GL_STATE)
    assert r.returncode == 0, r.stderr
    calls = (bin_dir / "kubectl.calls").read_text()
    for what in ("httproute gitlab", "deploy gitlab", "service gitlab", "secret gitlab-omnibus"):
        assert f"delete {what}" in calls, calls
    assert not (state / "secrets" / "gitlab-pat.token").exists()  # the token died with the pod's data
    assert (state / "secrets" / "gitlab-root.password").exists()  # generated once
    r, _, _ = _gl_run(tmp_path / "logs", "c_logs", state_files=GL_STATE)
    assert r.stdout.strip().splitlines()[-1] == "gitlab deploy/gitlab"


# --- readiness predicates of backend, gateway, sandbox and substrate ---
# Each runs the component's c_ready with kubectl (and helm, curl) replaced by shell functions that answer what a
# cluster in the wanted state would; one case per drift the predicate must catch.

BACKEND_READY_FAKES = r"""
kubectl() {
  case "$*" in
    *"get deploy postgres"*) printf '%s' "$PG_READY" ;;
    *"get deploy"*) printf '%s' "$LIVE" ;;
    *"ate get access-policy"*) printf '%s\n' "$POLICY" ;;
  esac
}
"""


def _backend_ready(
    tmp_path: Path, live: str, pg: str = "1", policy: str = "$BACKEND_SPIFFE_ID", image: str = BACKEND_IMAGE_REF
) -> int:
    snippet = BACKEND_READY_FAKES + f'LIVE="{live}" PG_READY="{pg}" POLICY="{policy}"\nc_ready'
    r, _, _ = _backend_run(tmp_path, snippet, state_files={"BACKEND_IMAGE": image + "\n" if image else ""})
    return r.returncode


def test_backend_is_ready_only_on_the_recorded_image_with_postgres_and_its_access_policy(tmp_path):
    assert _backend_ready(tmp_path / "ok", f"{BACKEND_IMAGE_REF} 1") == 0
    assert _backend_ready(tmp_path / "stale-image", f"localhost:5001/codemie-backend@sha256:{'d' * 64} 1") != 0
    assert _backend_ready(tmp_path / "not-ready", f"{BACKEND_IMAGE_REF} ") != 0
    assert _backend_ready(tmp_path / "no-postgres", f"{BACKEND_IMAGE_REF} 1", pg="") != 0
    assert _backend_ready(tmp_path / "no-policy", f"{BACKEND_IMAGE_REF} 1", policy="user:someone-else") != 0
    assert _backend_ready(tmp_path / "no-image", f"{BACKEND_IMAGE_REF} 1", image="") != 0


GATEWAY_READY_FAKES = r"""
kubectl() {
  case "$*" in
    diff*) cat >/dev/null; return "$DIFF_RC" ;;
    *"get crd"*) printf '%s' "$GATEWAY_API_VERSION" ;;
    *"get deploy agentgateway"*) printf '%s %s' "$AGENTGATEWAY_CONTROLLER_REPLICAS" "$AGENTGATEWAY_CONTROLLER_REPLICAS" ;;
    *"get clustertrustbundles"*)
      printf '{"items": [{"metadata": {"name": "a"}, "spec": {"signerName": "servicedns.podcert.ate.dev/identity", "trustBundle": "CA"}}]}' ;;
    *"get configmap"*) printf 'CA' ;;
    *"get gateway"*) printf 'True' ;;
    *"get svc"*)
      printf '{"items": [{"metadata": {"name": "%s"}, "spec": {"ports": [{"port": %s}, {"port": %s}, {"port": %s}]}}]}' \
        "${GW_HOST%%.*}" "$AINT_PORT" "$ALLM_PORT" "$GW_OPERATOR_PORT" ;;
  esac
}
helm() { local f=${6#^}; printf '[{"chart": "%s-%s", "status": "deployed"}]' "${f%\$}" "$AGENTGATEWAY_VERSION"; }
"""
GATEWAY_STATE = {
    "src/source-RUNTIME_SRC-deploy-substrate/networkpolicy-gateway.yaml": "kind: NetworkPolicy\nmetadata: {name: gw}\n"
}


def _gateway_run(tmp_path: Path, snippet: str) -> subprocess.CompletedProcess:
    r, _, _ = _run_llm(tmp_path, "gateway", "pki gateway", snippet, state_files=GATEWAY_STATE)
    return r


def test_gateway_policy_omits_the_legacy_mock_rule(tmp_path):
    snippet = """cat >"$(_gw_policy_file)" <<'YAML'
kind: NetworkPolicy
spec:
  egress:
  - to:
    - podSelector: {matchLabels: {app: codemie-backend}}
    ports:
    - {protocol: TCP, port: ${BACKEND_E5_PORT}}
  - to:
    - podSelector: {matchLabels: {app: llm-stub}}
    ports:
    - {protocol: TCP, port: ${LLM_STUB_PORT}}
  - to:
    - podSelector: {matchLabels: {app: gitlab}}
    ports:
    - {protocol: TCP, port: 80}
${PRIVATE_EGRESS_RULES}
YAML
GW_PRIVATE_EGRESS=10.10.0.0/16
_gw_policy_manifest
"""
    r = _gateway_run(tmp_path, snippet)
    assert r.returncode == 0, r.stderr
    assert "llm-stub" not in r.stdout
    assert "codemie-backend" in r.stdout
    assert "app: gitlab" in r.stdout
    assert "10.10.0.0/16" in r.stdout


def test_gateway_is_ready_only_while_the_live_routes_and_policy_equal_the_manifests(tmp_path):
    ok = _gateway_run(tmp_path / "ok", GATEWAY_READY_FAKES + "DIFF_RC=0\nc_ready")
    assert ok.returncode == 0, ok.stderr
    assert _gateway_run(tmp_path / "drift", GATEWAY_READY_FAKES + "DIFF_RC=1\nc_ready").returncode != 0


def test_gateway_is_not_ready_while_the_controller_replicas_are_not_all_ready(tmp_path):
    ready = 'printf \'%s %s\' "$AGENTGATEWAY_CONTROLLER_REPLICAS" "$AGENTGATEWAY_CONTROLLER_REPLICAS"'
    assert ready in GATEWAY_READY_FAKES
    drifted = GATEWAY_READY_FAKES.replace(ready, 'printf \'%s 0\' "$AGENTGATEWAY_CONTROLLER_REPLICAS"')
    r = _gateway_run(tmp_path, drifted + "DIFF_RC=0\nc_ready")
    assert r.returncode != 0


def test_gateway_refuses_an_empty_upstream_allowlist(tmp_path):
    r = _gateway_run(tmp_path, 'GW_UPSTREAMS=" "\n_gw_integration_route')
    assert r.returncode != 0
    assert "GW_UPSTREAMS is empty" in r.stderr
    assert "matches:" not in r.stdout


SANDBOX_READY_FAKES = r"""
REGISTRY=localhost:5001
curl() { return "$CURL_RC"; }
kubectl() {
  case "$*" in
    diff*) cat >/dev/null ;;
    *"get workerpool"*) printf '%s' "$STAND_WORKERS" ;;
    "ate get actor-template"*) printf '%s' "$LIVE" ;;
  esac
}
_sbx_egress_policy >"$STAND_STATE_DIR/EGRESS_POLICY"
LIVE=$(_sbx_template_body | python3 -I -c '
import json, sys
d = json.load(sys.stdin)
d["status"] = {"goldenSnapshotStatus": json.loads(sys.argv[1])}
d["metadata"]["createTime"] = "2099-01-01T00:00:00Z"
print(json.dumps(d))
' "$GSS")
"""


def _sandbox_ready(tmp_path: Path, gss: str = '{"goldenTag": "g1"}', curl_rc: int = 0, image: bool = True) -> int:
    state = {f"src/source-RUNTIME_SRC/deploy/substrate/{name}": text for name, text in FIXTURE_MANIFESTS.items()}
    state["WORKER_IMAGE"] = WORKER_IMAGE_REF + "\n"
    state["SANDBOX_IMAGE"] = SANDBOX_REF + "\n" if image else ""
    snippet = f"GSS='{gss}' CURL_RC={curl_rc}\n" + SANDBOX_READY_FAKES + "c_ready"
    r, _, _ = _run_llm(tmp_path, "sandbox", "pki substrate sandbox", snippet, state_files=state)
    return r.returncode


def test_sandbox_is_ready_only_with_a_pushed_digest_and_a_golden_template(tmp_path):
    assert _sandbox_ready(tmp_path / "ok") == 0
    assert _sandbox_ready(tmp_path / "no-digest", image=False) != 0
    assert _sandbox_ready(tmp_path / "not-in-registry", curl_rc=22) != 0
    assert _sandbox_ready(tmp_path / "no-golden", gss="{}") != 0


SUBSTRATE_READY_FAKES = r"""
mkdir -p "$(_sb_assets_dir)"
_sb_assets_marker >"$(_sb_assets_dir)/.asset-versions"
kubectl() {
  case "$*" in
    *"get deploy atenet-router -o json") printf '%s' "$ROUTER_JSON" ;;
    *"get deploy -o name") echo deployment.apps/x ;;
    *"get workerpool"*) printf 'worker@img' ;;
    "ate get actor-templates"*) printf '%s\n' "$SUBSTRATE_DEMO_TEMPLATE" ;;
    "get nodes -o json") printf '{"items": [{"metadata": {"name": "n"}, "status": {"capacity": {"ate.dev/kvm": "1"}}}]}' ;;
    *"get networkpolicy"*) printf '{"spec": {"a": 1}}' ;;
    "create --dry-run=client"*) cat >/dev/null; printf '{"spec": {"a": 1}}' ;;
  esac
}
"""


def _substrate_ready(tmp_path: Path, ids: str, worker_image: bool = True, demo_template: bool = True) -> int:
    fakes = SUBSTRATE_READY_FAKES
    if not demo_template:
        listed = "printf '%s\\n' \"$SUBSTRATE_DEMO_TEMPLATE\""
        assert listed in fakes
        fakes = fakes.replace(listed, "printf 'other\\n'")
    snippet = (
        fakes
        + f"IDS=$(_sb_ids {ids} | sed 's#^#spiffe://#' | paste -sd, -)\n"
        + 'ROUTER_JSON=\'{"spec": {"template": {"spec": {"containers": [{"name": "atenet-router", "args": '
        + "[\"--ingress-allowed-spiffe-ids='\"$IDS\"'\"]}]}}}}'\n"
        + "c_ready"
    )
    state = {"WORKER_IMAGE": "worker@img\n" if worker_image else ""}
    r, _, _ = _run_llm(tmp_path, "substrate", "pki substrate", snippet, state_files=state)
    return r.returncode


def test_substrate_is_ready_only_with_the_backend_in_the_router_allowlist(tmp_path):
    every = '"$ROUTER_CLIENT_ID" "$ROUTER_INGRESS_IDS" "$BACKEND_SPIFFE_ID"'
    assert _substrate_ready(tmp_path / "ok", every) == 0
    # the allowlist the router carries lacks the backend's SPIFFE id (the stand's client id only)
    assert _substrate_ready(tmp_path / "no-backend", '"$ROUTER_CLIENT_ID"') != 0
    assert _substrate_ready(tmp_path / "no-worker-image", every, worker_image=False) != 0
    assert _substrate_ready(tmp_path / "no-demo-template", every, demo_template=False) != 0


def test_substrate_assets_follow_the_installer_of_the_pinned_tag():
    # Substrate v1.1.0 takes the guest kernel and rootfs from kata-static-substrate and virtiofsd from kata-static
    text = (COMPONENTS_DIR / "substrate" / "component.sh").read_text()
    inputs = _decl("substrate", "INPUTS")[0].split()
    assert "SUBSTRATE_KATA_SUBSTRATE_SHA256" in inputs and "SUBSTRATE_KATA_SHA256" in inputs
    assert "kata-static-substrate-$SUBSTRATE_KATA_VERSION-arm64.tar.zst" in text
    assert "kata-static-$SUBSTRATE_KATA_VERSION-arm64.tar.zst" in text
    assert "kata-containers-substrate.img" in text
    assert '"$SUBSTRATE_KATA_SUBSTRATE_SHA256"' in text and '"$SUBSTRATE_KATA_SHA256"' in text
