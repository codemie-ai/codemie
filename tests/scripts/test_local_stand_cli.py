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

"""Entrypoint, config layering, error format and static rules of the local stand (EPMCDME-17754, AC1/AC9/AC12/AC13)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.scripts.local_stand_util import STAND_DIR, run_stand

COMMANDS = ["doctor", "up", "status", "logs", "info", "down"]


def _stand_files() -> list[Path]:
    return sorted(p for p in STAND_DIR.rglob("*") if p.is_file())


def _shell_files() -> list[Path]:
    out = []
    for p in _stand_files():
        if p.suffix == ".sh" or p.name == "codeminion-stand":
            out.append(p)
    return out


@pytest.mark.parametrize("args", [["--help"], []])
def test_usage_lists_commands_and_exits_zero(tmp_path, args):
    r = run_stand(args, tmp_path)
    assert r.returncode == 0, r.output
    for cmd in COMMANDS:
        assert re.search(rf"\b{cmd}\b", r.stdout), f"{cmd} missing from usage"


def test_unknown_command_fails_with_usage(tmp_path):
    r = run_stand(["frobnicate"], tmp_path)
    assert r.returncode != 0
    assert "frobnicate" in r.output
    assert "up" in r.output and "doctor" in r.output


@pytest.mark.parametrize("path", _shell_files(), ids=lambda p: str(p.relative_to(STAND_DIR)))
def test_shell_syntax(path):
    subprocess.run(["bash", "-n", str(path)], check=True)


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
@pytest.mark.parametrize("path", _shell_files(), ids=lambda p: str(p.relative_to(STAND_DIR)))
def test_shellcheck(path):
    subprocess.run(["shellcheck", "-x", str(path)], check=True)


def _names_env_defaults() -> dict[str, str]:
    values = {}
    for line in (STAND_DIR / "components" / "names.env").read_text().splitlines():
        m = re.match(r':\s+"\$\{(\w+):=(.*)\}"', line)
        if m:
            values[m.group(1)] = m.group(2)
    return values


def test_names_env_defaults_do_not_collide():
    v = _names_env_defaults()
    assert v["STAND_VM"] == "codemie-local-stand"
    assert v["BACKEND_PORT"] == "28080"
    assert v["UI_PORT"] == "25173"
    assert v["STAND_BIND"] == "127.0.0.1"
    forbidden = {"8080", "5173", "3000", "8081", "18080"}
    # only host ports can collide; Service and listener ports inside the cluster are marked "# in-cluster"
    text = (STAND_DIR / "components" / "names.env").read_text()
    in_cluster = set(re.findall(r"\$\{(\w+):=[^\n]*# in-cluster", text))
    ports = {val for key, val in v.items() if key.endswith("_PORT") and key not in in_cluster}
    assert {"BACKEND_PORT", "UI_PORT"} <= {key for key in v if key.endswith("_PORT") and key not in in_cluster}
    assert not (ports & forbidden)
    assert not v["STAND_VM"].startswith("cm-") and v["STAND_VM"] != "codeminions-stand"


def test_names_env_pins_versions():
    v = _names_env_defaults()
    assert v["SUBSTRATE_TAG"] == "v1.1.0"
    assert v["AGENTGATEWAY_VERSION"] == "v1.8.1"
    assert v["GATEWAY_API_VERSION"] == "v1.6.3"
    for key in ("GO_VERSION", "KUBECTL_VERSION", "HELM_VERSION"):
        assert v[key]


def test_default_stand_home_is_under_home(tmp_path):
    r = run_stand(["info", "--print-config"], tmp_path)
    assert f"STAND_HOME={r.home}/.codemie-local-stand" in r.stdout, r.output


def test_config_precedence(tmp_path):
    comps = tmp_path / "c"
    (comps / "x").mkdir(parents=True)
    (comps / "names.env").write_text(
        ': "${PREC_A:=names}"\n: "${PREC_B:=names}"\n: "${PREC_C:=names}"\n'
        ': "${PREC_D:=names}"\n: "${PREC_E:=names}"\n'
    )
    (comps / "x" / "defaults.env").write_text(
        ': "${PREC_B:=defaults}"\n: "${PREC_C:=defaults}"\n' ': "${PREC_D:=defaults}"\n: "${PREC_E:=defaults}"\n'
    )
    profiles = tmp_path / "p"
    profiles.mkdir()
    (profiles / "t.env").write_text(': "${PREC_C:=profile}"\n: "${PREC_D:=profile}"\n: "${PREC_E:=profile}"\n')
    home = tmp_path / "home" / ".codemie-local-stand"
    home.mkdir(parents=True)
    (home / "stand.env").write_text(': "${PREC_D:=standenv}"\n: "${PREC_E:=standenv}"\n')
    r = run_stand(
        ["info", "--print-config"],
        tmp_path,
        env={
            "STAND_COMPONENTS_DIR": str(comps),
            "STAND_PROFILES_DIR": str(profiles),
            "STAND_PROFILE": "t",
            "PREC_E": "environment",
        },
    )
    assert r.returncode == 0, r.output
    got = dict(re.findall(r"^(PREC_\w)=(.*)$", r.stdout, re.M))
    assert got == {
        "PREC_A": "names",
        "PREC_B": "defaults",
        "PREC_C": "profile",
        "PREC_D": "standenv",
        "PREC_E": "environment",
    }


def test_stand_env_plain_lines_never_override_the_environment(tmp_path):
    comps = tmp_path / "c"
    comps.mkdir()
    (comps / "names.env").write_text(': "${PLAIN_A:=names}"\n')
    profiles = tmp_path / "p"
    profiles.mkdir()
    home = tmp_path / "home" / ".codemie-local-stand"
    home.mkdir(parents=True)
    (home / "stand.env").write_text("PLAIN_A=standenv\nPLAIN_B=standenv\nexport PLAIN_C=standenv\n")
    r = run_stand(
        ["info", "--print-config"],
        tmp_path,
        env={
            "STAND_COMPONENTS_DIR": str(comps),
            "STAND_PROFILES_DIR": str(profiles),
            "PLAIN_A": "environment",
            "PLAIN_C": "environment",
        },
    )
    assert r.returncode == 0, r.output
    got = dict(re.findall(r"^(PLAIN_\w)=(.*)$", r.stdout, re.M))
    assert got == {"PLAIN_A": "environment", "PLAIN_B": "standenv", "PLAIN_C": "environment"}


def test_backend_source_defaults_apply_to_every_command(tmp_path):
    r = run_stand(["info", "--print-config"], tmp_path)
    assert r.returncode == 0, r.output
    assert f"BACKEND_SRC={ROOT}" in r.stdout.splitlines(), r.stdout
    assert "BACKEND_REF=main" in r.stdout.splitlines(), r.stdout
    assert f"BACKEND_ENV_FILE={ROOT / '.env'}" in r.stdout.splitlines(), r.stdout
    r = run_stand(["info"], tmp_path, env={"BACKEND_SRC": "", "BACKEND_REF": ""})
    assert r.returncode == 0, r.output
    assert f"source backend: {ROOT} @ main = " in r.stdout, r.stdout


def test_fail_prints_component_step_observed_and_continue(tmp_path):
    r = run_stand(["__fail", "gateway", "install", "pod Pending"], tmp_path)
    assert r.returncode != 0
    assert "gateway" in r.stderr and "install" in r.stderr and "pod Pending" in r.stderr
    assert r.stderr.rstrip().splitlines()[-1].endswith("continue with: codeminion-stand up gateway")


def test_print_flag_prints_instead_of_running(tmp_path):
    r = run_stand(["__run", "--print", "touch", str(tmp_path / "marker")], tmp_path)
    assert r.returncode == 0, r.output
    assert "touch" in r.stdout
    assert not (tmp_path / "marker").exists()
    r = run_stand(["__run", "touch", str(tmp_path / "marker")], tmp_path)
    assert (tmp_path / "marker").exists()


def test_bounded_times_out(tmp_path):
    r = run_stand(["__bounded", "1", "sleep", "30"], tmp_path, timeout=20)
    assert r.returncode != 0
    assert "timed out after 1s" in r.stderr


def test_every_command_dispatches(tmp_path):
    for cmd in COMMANDS:
        r = run_stand([cmd, "--help"], tmp_path)
        assert r.returncode == 0, (cmd, r.output)


# --- static rules over the whole tree (AC12 / AC13) ---
# A file literally named `.env`: `.env` at a path-segment start (after start, space, quote, `=`, `(` or `/`) and not
# the front of a longer name. stand.env, defaults.env, `${PROFILE}.env` are not matches.
_DOT_ENV_READ = re.compile(r"""(?:^|[\s"'=(/])\.env(?![A-Za-z0-9_\-.])""", re.M)
_KUBE = re.compile(r"~/\.kube|\$HOME/\.kube|\$\{HOME\}/\.kube|\bKUBECONFIG=~")


@pytest.mark.parametrize("path", _stand_files(), ids=lambda p: str(p.relative_to(STAND_DIR)))
def test_dotenv_access_is_backend_only_and_no_user_kubeconfig(path):
    text = path.read_text()
    if path.relative_to(STAND_DIR).as_posix() not in {"lib/common.sh", "README.md"}:
        assert not _DOT_ENV_READ.search(text), f"{path} reads a file named .env"
    assert not _KUBE.search(text), f"{path} touches ~/.kube"


ROOT = STAND_DIR.parents[1]


def _make(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["make", "-s", *args], cwd=ROOT, capture_output=True, text=True, timeout=60)


def test_make_stand_without_args_prints_usage():
    result = _make("codeminion-stand")
    assert result.returncode == 0, result.stderr
    assert "usage: codeminion-stand" in result.stdout


def test_make_stand_passes_args():
    result = _make("codeminion-stand", "ARGS=--help")
    assert result.returncode == 0, result.stderr
    assert "usage: codeminion-stand" in result.stdout
    assert "doctor" in result.stdout


def test_readme_exists_and_is_linked_from_root_readme():
    readme = STAND_DIR / "README.md"
    assert readme.is_file()
    assert "scripts/local-stand/README.md" in (ROOT / "README.md").read_text()
    text = readme.read_text()
    for needle in (
        "BACKEND_SRC",
        "BACKEND_REF",
        "RUNTIME_SRC",
        "UI_SRC",
        "stand.env",
        "with-gitlab",
        "BACKEND_ENV_FILE",
        "doctor",
    ):
        assert needle in text, needle


@pytest.mark.parametrize(
    ("sub", "dest"),
    [
        (".", "source-RUNTIME_SRC"),
        ("./", "source-RUNTIME_SRC"),
        ("deploy/substrate", "source-RUNTIME_SRC-deploy-substrate"),
        ("deploy/substrate/", "source-RUNTIME_SRC-deploy-substrate"),
    ],
)
def test_sync_sources_of_one_checkout_land_in_separate_directories(tmp_path, sub, dest):
    # gateway syncs RUNTIME_SRC:deploy/substrate and sandbox the whole RUNTIME_SRC; with one directory the sandbox's
    # copy replaced the gateway's NetworkPolicy file and the gateway read as not ready after a successful up.
    r = run_stand(["__run", "source_dest", "RUNTIME_SRC", sub], tmp_path)
    assert r.returncode == 0, r.output
    assert r.stdout.strip() == dest
