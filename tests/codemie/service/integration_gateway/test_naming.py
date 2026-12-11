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

"""Core and contract carry no vendor wire names; no tree mentions the product the gateway serves."""

from __future__ import annotations

import re
from pathlib import Path

import codemie.service.integration_gateway as gateway

_ROOT = Path(gateway.__file__).parent
_REPO = Path(__file__).resolve().parents[4]
_SRC = _ROOT.parents[2]
_CODEMIE = _ROOT.parents[1]
_VENDOR_TERMS = (
    "agent" + "gateway",
    "env" + "oy",
    "ext_" + "authz",
    "x-codemie-caller-" + "token",
    "x-codemie-" + "route",
    "x-codemie-orig-",
)
_PRODUCT_TERM = "min" + "ion"
_GIT_PROVIDER_TERMS = ("git" + "hub", "git" + "lab")
# Wire header names belong to the adapters. The one recorded exception: render.py names the approval-id header of a
# deny answer itself (callers read it whatever the edge).
_WIRE_HEADER = re.compile(r"x-codemie-[a-z0-9-]+", re.IGNORECASE)
_CORE_WIRE_HEADER_EXCEPTIONS = {"render.py": {"x-codemie-approval-id"}}


def _scan(files: list[Path], terms: tuple[str, ...]) -> list[str]:
    """`file: term` for every term found, case-insensitively, in the text of the files."""
    hits = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="ignore").casefold()
        hits += [f"{path}: {term}" for term in terms if term.casefold() in text]
    return hits


def _files(root: Path, *, skip: str | None = None) -> list[Path]:
    return [
        p
        for p in sorted(root.rglob("*"))
        if p.is_file() and "__pycache__" not in p.parts and not (skip and skip in p.relative_to(root).parts)
    ]


def test_scanner_finds_terms_case_insensitively(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("uses Env" + "oy here", encoding="utf-8")
    (tmp_path / "b.txt").write_text("clean", encoding="utf-8")

    assert _scan([tmp_path / "a.txt", tmp_path / "b.txt"], _VENDOR_TERMS) == [f"{tmp_path / 'a.txt'}: env" + "oy"]


def test_core_and_contract_hold_no_vendor_names() -> None:
    files = _files(_ROOT, skip="adapters")

    assert files
    assert _scan(files, _VENDOR_TERMS) == []


def test_no_tree_names_the_product() -> None:
    trees = [_ROOT, _REPO / "integration-gateway", _CODEMIE / "service" / "integration_audit"]
    files = [f for tree in trees if tree.exists() for f in _files(tree)]
    files += [
        _CODEMIE / "rest_api" / "models" / "integration_gateway_audit.py",
        _CODEMIE / "repository" / "integration_gateway_audit_repository.py",
        _CODEMIE / "rest_api" / "routers" / "integration_gateway_alerts.py",
        _CODEMIE / "rest_api" / "routers" / "integration_gateway_llm.py",
        _CODEMIE / "rest_api" / "routers" / "integration_gateway_llm_attribution.py",
        _CODEMIE / "service" / "integration_llm" / "caller.py",
        _SRC / "external" / "alembic" / "versions" / "3f7a91c2d4e8_integration_gateway_audit.py",
    ]

    assert files
    assert _scan(files, (_PRODUCT_TERM,)) == []


def test_core_python_names_no_git_provider() -> None:
    files = [
        p for p in _files(_ROOT) if p.suffix == ".py" and not {"adapters", "contract"} & set(p.relative_to(_ROOT).parts)
    ]

    assert files
    assert _scan(files, _GIT_PROVIDER_TERMS) == []


def test_authz_router_holds_no_vendor_or_product_names() -> None:
    router = _CODEMIE / "rest_api" / "routers" / "integration_gateway_authz.py"

    assert _scan([router], (*_VENDOR_TERMS, _PRODUCT_TERM, "partial-body")) == []


def test_core_names_no_wire_header_except_the_recorded_ones() -> None:
    hits = {
        f"{path.relative_to(_ROOT)}: {name}"
        for path in _files(_ROOT, skip="adapters")
        for name in {m.lower() for m in _WIRE_HEADER.findall(path.read_text(encoding="utf-8", errors="ignore"))}
        if name not in _CORE_WIRE_HEADER_EXCEPTIONS.get(str(path.relative_to(_ROOT)), set())
    }

    assert hits == set()
