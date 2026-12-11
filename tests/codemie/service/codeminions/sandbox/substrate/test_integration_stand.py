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

"""Opt-in READ-ONLY integration check against a real Substrate stand (AC11).

Skipped unless all of these are set; nothing is contacted otherwise:
  CODEMINIONS_IT_ENDPOINT, CODEMINIONS_IT_ATESPACE, CODEMINIONS_IT_CA_PATH,
  CODEMINIONS_IT_BUNDLE_PATH, CODEMINIONS_IT_VERSION  (optional: CODEMINIONS_IT_TLS_SERVER_NAME)

Run it explicitly:
  CODEMINIONS_IT_ENDPOINT=... CODEMINIONS_IT_ATESPACE=... CODEMINIONS_IT_CA_PATH=... \\
  CODEMINIONS_IT_BUNDLE_PATH=... CODEMINIONS_IT_VERSION=... \\
  poetry run pytest tests/codemie/service/codeminions/sandbox/substrate/test_integration_stand.py -n 0 -q -rs

The test only lists and diffs. It never creates, suspends, resumes, snapshots or deletes anything.
The sentinel answer is recorded as a pytest property and is not asserted.
"""

from __future__ import annotations

import os

import grpc
import pytest

from codemie.configs import config
from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2 as pb
from codemie.service.codeminions.sandbox.substrate.ateapi.v1 import ateapi_pb2_grpc as pb_grpc
from codemie.service.codeminions.runtime import CodeMinionsRuntime
from codemie.service.codeminions.sandbox.substrate.provider import CONFINEMENT_REASON
from codemie.service.codeminions.sandbox.errors import ProviderUnavailable
from codemie.service.codeminions.sandbox.substrate.settings import SENTINEL_ATESPACE, SubstrateSettings, static_verdict
from tests.codemie.service.codeminions.provider_env import set_provider_env

_REQUIRED = (
    "CODEMINIONS_IT_ENDPOINT",
    "CODEMINIONS_IT_ATESPACE",
    "CODEMINIONS_IT_CA_PATH",
    "CODEMINIONS_IT_BUNDLE_PATH",
    "CODEMINIONS_IT_VERSION",
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not all(os.environ.get(name) for name in _REQUIRED),
        reason="set CODEMINIONS_IT_ENDPOINT/ATESPACE/CA_PATH/BUNDLE_PATH/VERSION to run against a real stand",
    ),
]


def _provider_env(monkeypatch) -> None:
    env = os.environ
    set_provider_env(
        monkeypatch,
        {
            "CODEMINIONS_SUBSTRATE_ENDPOINT": env["CODEMINIONS_IT_ENDPOINT"],
            "CODEMINIONS_SUBSTRATE_ATESPACE": env["CODEMINIONS_IT_ATESPACE"],
            "CODEMINIONS_SUBSTRATE_TEMPLATE": "",
            "CODEMINIONS_SUBSTRATE_CA_PATH": env["CODEMINIONS_IT_CA_PATH"],
            "CODEMINIONS_SUBSTRATE_BUNDLE_PATH": env["CODEMINIONS_IT_BUNDLE_PATH"],
            "CODEMINIONS_SUBSTRATE_TLS_SERVER_NAME": env.get("CODEMINIONS_IT_TLS_SERVER_NAME", ""),
            "CODEMINIONS_SUBSTRATE_VERSION": env["CODEMINIONS_IT_VERSION"],
            "CODEMINIONS_SUBSTRATE_READ_DEADLINE_S": 10,
            "CODEMINIONS_SUBSTRATE_MUTATION_DEADLINE_S": 30,
            "CODEMINIONS_SUBSTRATE_PROBE_DEADLINE_S": 10,
            "CODEMINIONS_SUBSTRATE_REPROBE_INTERVAL_S": 30,
            "CODEMINIONS_ROUTER_BASE_URL": "",
        },
    )


async def _sentinel_code(runtime: CodeMinionsRuntime) -> str:
    """Read-only ListActors on the sentinel atespace; returns the status name of the answer."""
    channel = await runtime._channels.get()
    request = pb.ListActorsRequest(atespace=SENTINEL_ATESPACE, options=pb.ListOptions(page_size=1))
    try:
        await pb_grpc.ControlStub(channel).ListActors(request, timeout=10, wait_for_ready=True)
    except grpc.aio.AioRpcError as error:
        return error.code().name
    return "OK"


async def _read_only_checks(target) -> None:
    actors = await target.list()
    snapshots = await target.list_snapshots()
    diff = await target.diff(set(), set())
    assert isinstance(actors, list)
    assert isinstance(snapshots, list)
    assert not diff.missing_actors
    assert not diff.missing_snapshots


async def test_read_only_against_stand(record_property, monkeypatch):
    _provider_env(monkeypatch)
    assert static_verdict(SubstrateSettings.load()) is None

    runtime = CodeMinionsRuntime(config)
    try:
        verdict = await runtime.availability()
        record_property("sentinel_answer", await _sentinel_code(runtime))
        record_property("runtime_available", verdict.available)
        if verdict.available:
            await _read_only_checks(runtime.port)
        else:
            assert verdict.reason == CONFINEMENT_REASON
            with pytest.raises(ProviderUnavailable):
                await runtime.port.list()
            await _read_only_checks(runtime._instance.port)
    finally:
        await runtime.close()
