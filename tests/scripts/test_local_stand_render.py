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

"""Strict manifest renderer of the local stand (EPMCDME-17754, AC2)."""

from __future__ import annotations

from pathlib import Path

from tests.scripts.local_stand_util import run_stand


def _render(tmp_path: Path, template: str, env: dict[str, str] | None = None):
    manifest = tmp_path / "m.yaml"
    manifest.write_text(template)
    return manifest, run_stand(["__render", str(manifest)], tmp_path, env=env)


def test_known_names_substitute(tmp_path):
    _, r = _render(tmp_path, "image: ${WORKER_IMAGE}\nname: ${A_B}\n", {"WORKER_IMAGE": "w:1", "A_B": "x&y"})
    assert r.returncode == 0, r.stderr
    assert r.stdout == "image: w:1\nname: x&y\n"


def test_unknown_name_fails_naming_file_and_name_with_empty_stdout(tmp_path):
    manifest, r = _render(tmp_path, "a: ${KNOWN}\nb: ${NOPE_ONE}\n", {"KNOWN": "k"})
    assert r.returncode != 0
    assert r.stdout == ""
    assert str(manifest) in r.stderr
    assert "NOPE_ONE" in r.stderr


def test_all_unknown_names_are_reported_together(tmp_path):
    _, r = _render(tmp_path, "${AAA_X}\n${BBB_Y}\n${AAA_X}\n")
    assert r.returncode != 0
    assert r.stdout == ""
    assert "AAA_X" in r.stderr and "BBB_Y" in r.stderr


def test_double_dollar_renders_literal(tmp_path):
    _, r = _render(tmp_path, "sh: $${X} and ${V}\n", {"V": "v"})
    assert r.returncode == 0, r.stderr
    assert r.stdout == "sh: ${X} and v\n"


def test_escaped_name_is_not_required_to_be_set(tmp_path):
    _, r = _render(tmp_path, "echo $${UNSET_ONE}\n")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "echo ${UNSET_ONE}\n"


def test_value_containing_placeholder_is_not_expanded_again(tmp_path):
    _, r = _render(tmp_path, "v: ${A_V}\n", {"A_V": "${B_V}", "B_V": "no"})
    assert r.returncode == 0, r.stderr
    assert r.stdout == "v: ${B_V}\n"


def test_set_but_empty_value_is_allowed(tmp_path):
    _, r = _render(tmp_path, "v: [${E_V}]\n", {"E_V": ""})
    assert r.returncode == 0, r.stderr
    assert r.stdout == "v: []\n"


def test_missing_file_fails(tmp_path):
    r = run_stand(["__render", str(tmp_path / "absent.yaml")], tmp_path)
    assert r.returncode != 0
    assert r.stdout == ""
    assert "absent.yaml" in r.stderr


def test_defaults_env_of_a_component_is_visible(tmp_path):
    comps = tmp_path / "comps"
    (comps / "c1").mkdir(parents=True)
    (comps / "c1" / "defaults.env").write_text(': "${C1_PORT:=4321}"\n')
    _, r = _render(tmp_path, "p: ${C1_PORT}\n", {"STAND_COMPONENTS_DIR": str(comps)})
    assert r.returncode == 0, r.stderr
    assert r.stdout == "p: 4321\n"
