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

"""Profiles, NEEDS ordering, PROVIDES roles and orphaned components of the local stand (EPMCDME-17754, AC4)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.scripts.local_stand_util import STAND_DIR, run_stand


def _component(root: Path, name: str, needs: str = "", provides: str = "") -> None:
    d = root / "components" / name
    d.mkdir(parents=True, exist_ok=True)
    lines = [f'NEEDS="{needs}"', "KIND=host"]
    if provides:
        lines.append(f'PROVIDES="{provides}"')
    lines += ["c_apply() { :; }", "c_ready() { :; }", "c_delete() { :; }"]
    (d / "component.sh").write_text("\n".join(lines) + "\n")


def _profile(root: Path, name: str, components: list[str]) -> None:
    p = root / "profiles"
    p.mkdir(parents=True, exist_ok=True)
    (p / f"{name}.env").write_text(f': "${{STAND_COMPONENTS:={" ".join(components)}}}"\n')


def _stand(tmp_path: Path, *args: str):
    env = {
        "STAND_COMPONENTS_DIR": str(tmp_path / "components"),
        "STAND_PROFILES_DIR": str(tmp_path / "profiles"),
    }
    return run_stand(list(args), tmp_path, env=env)


def test_order_follows_needs_not_profile_order(tmp_path):
    _component(tmp_path, "a", needs="b c")
    _component(tmp_path, "b", needs="c")
    _component(tmp_path, "c")
    _profile(tmp_path, "p", ["a", "b", "c"])
    r = _stand(tmp_path, "__order", "p")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["c", "b", "a"]


def test_independent_components_keep_profile_order(tmp_path):
    for n in ("x", "y", "z"):
        _component(tmp_path, n)
    _profile(tmp_path, "p", ["z", "x", "y"])
    assert _stand(tmp_path, "__order", "p").stdout.split() == ["z", "x", "y"]


def test_cycle_fails_naming_its_components(tmp_path):
    _component(tmp_path, "a", needs="b")
    _component(tmp_path, "b", needs="c")
    _component(tmp_path, "c", needs="a")
    _component(tmp_path, "d", needs="a")
    _profile(tmp_path, "p", ["a", "b", "c", "d"])
    r = _stand(tmp_path, "__order", "p")
    assert r.returncode != 0
    assert r.stdout == ""
    assert "cycle" in r.stderr
    for n in ("a", "b", "c"):
        assert f" {n}" in r.stderr or f"{n} " in r.stderr


def test_missing_dependency_names_both(tmp_path):
    _component(tmp_path, "app", needs="db")
    _profile(tmp_path, "p", ["app"])
    r = _stand(tmp_path, "__order", "p")
    assert r.returncode != 0
    assert "app" in r.stderr and "db" in r.stderr


def test_role_resolves_to_its_single_enabled_provider(tmp_path):
    _component(tmp_path, "app", needs="llm")
    _component(tmp_path, "stub", provides="llm")
    _component(tmp_path, "real", provides="llm")  # on disk, not enabled
    _profile(tmp_path, "p", ["app", "stub"])
    assert _stand(tmp_path, "__order", "p").stdout.split() == ["stub", "app"]
    r = _stand(tmp_path, "__provider", "p", "llm")
    assert r.returncode == 0 and r.stdout.strip() == "stub"


def test_role_with_no_enabled_provider_fails_naming_role(tmp_path):
    _component(tmp_path, "app", needs="llm")
    _component(tmp_path, "stub", provides="llm")  # exists but not enabled
    _profile(tmp_path, "p", ["app"])
    r = _stand(tmp_path, "__order", "p")
    assert r.returncode != 0
    assert "llm" in r.stderr and "app" in r.stderr


def test_role_with_two_enabled_providers_fails_naming_providers(tmp_path):
    _component(tmp_path, "app", needs="llm")
    _component(tmp_path, "stub", provides="llm")
    _component(tmp_path, "real", provides="llm")
    _profile(tmp_path, "p", ["app", "stub", "real"])
    r = _stand(tmp_path, "__order", "p")
    assert r.returncode != 0
    assert "llm" in r.stderr and "stub" in r.stderr and "real" in r.stderr


def test_orphans_are_reported_and_never_ordered(tmp_path):
    _component(tmp_path, "a")
    _component(tmp_path, "old")
    _component(tmp_path, "gitlab")
    (tmp_path / "components" / "names.env").write_text("")  # a file, not a component
    _profile(tmp_path, "p", ["a"])
    r = _stand(tmp_path, "__orphans", "p")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["gitlab", "old"]
    assert _stand(tmp_path, "__order", "p").stdout.split() == ["a"]


def test_unknown_profile_and_component_without_directory_fail(tmp_path):
    _profile(tmp_path, "p", ["ghost"])
    (tmp_path / "components").mkdir()
    assert "ghost" in _stand(tmp_path, "__order", "p").stderr
    r = _stand(tmp_path, "__order", "nope")
    assert r.returncode != 0 and "nope" in r.stderr


def _real_profile(name: str) -> list[str]:
    text = (STAND_DIR / "profiles" / f"{name}.env").read_text()
    return text.split(":=", 1)[1].split("}", 1)[0].split()


DEFAULT = "pki substrate gateway sandbox backend bootstrap ui".split()


@pytest.mark.parametrize(
    "name,expected",
    [
        ("default", DEFAULT),
        ("with-gitlab", DEFAULT + ["gitlab"]),
    ],
)
def test_shipped_profiles_list_enabled_components(name, expected):
    assert _real_profile(name) == expected
