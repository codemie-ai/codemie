# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""Committed Substrate gRPC stubs must equal a fresh protoc run (`make substrate-stubs`)."""

from __future__ import annotations

import importlib
import importlib.resources
from pathlib import Path

import pytest
from grpc_tools import protoc

SRC_ROOT = Path(__file__).resolve().parents[6] / "src"
PROTO_REL = "codemie/service/codeminions/sandbox/substrate/ateapi/v1/ateapi.proto"
STUB_DIR_REL = Path("codemie/service/codeminions/sandbox/substrate/ateapi/v1")
STUB_FILES = ("ateapi_pb2.py", "ateapi_pb2.pyi", "ateapi_pb2_grpc.py")


@pytest.fixture(scope="module")
def generated_dir(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("substrate_stubs")
    # protoc resolves the proto by its path under -I and writes the same package layout into out.
    code = protoc.main(
        [
            "grpc_tools.protoc",
            f"-I{SRC_ROOT}",
            f"-I{importlib.resources.files('grpc_tools') / '_proto'}",
            f"--python_out={out}",
            f"--pyi_out={out}",
            f"--grpc_python_out={out}",
            PROTO_REL,
        ]
    )
    assert code == 0
    return out / STUB_DIR_REL


@pytest.mark.parametrize("name", STUB_FILES)
def test_committed_stub_matches_fresh_protoc_output(generated_dir, name):
    committed = SRC_ROOT / STUB_DIR_REL / name

    assert committed.is_file(), f"{name} is missing; run `make substrate-stubs`"
    assert committed.read_bytes() == (generated_dir / name).read_bytes(), f"{name} is stale; run `make substrate-stubs`"


def test_grpc_module_imports_pb2_by_package_path():
    source = (SRC_ROOT / STUB_DIR_REL / "ateapi_pb2_grpc.py").read_text()

    assert "from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2" in source


def test_grpc_stub_module_is_importable():
    module = importlib.import_module("codemie.service.codeminions.sandbox.substrate.ateapi.v1.ateapi_pb2_grpc")

    assert any(name.endswith("Stub") for name in dir(module))
