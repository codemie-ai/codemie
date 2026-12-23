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

"""The process wiring takes its transport from the runtime and never raises on provider issues (AC6b)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from codemie.configs import config
from codemie.service.codeminions import wiring
from codemie.service.codeminions.channel.client import UnavailableTransport
from codemie.service.codeminions.runtime import CodeMinionsRuntime
from tests.codemie.service.codeminions.provider_env import set_provider_env


def test_no_runtime_builds_with_the_unavailable_transport(monkeypatch):
    set_provider_env(monkeypatch, {"CODEMINIONS_ROUTER_POOL_SIZE": "many"})

    built = wiring.CodeMinionsWiring.from_config(None)

    assert isinstance(built._transport, UnavailableTransport)


def test_runtime_without_an_instance_builds_with_the_unavailable_transport(monkeypatch):
    set_provider_env(monkeypatch, {"CODEMINIONS_ROUTER_POOL_SIZE": "many"})
    runtime = CodeMinionsRuntime(config)
    assert runtime.transport() is None

    built = wiring.CodeMinionsWiring.from_config(runtime)

    assert isinstance(built._transport, UnavailableTransport)


def test_runtime_with_an_instance_hands_over_its_transport():
    runtime = MagicMock()

    built = wiring.CodeMinionsWiring.from_config(runtime)

    assert built._transport is runtime.transport.return_value
    assert built.client._transport is runtime.transport.return_value


def test_wiring_wake_lifecycle_listens_only_on_postgres():
    built = wiring.CodeMinionsWiring.from_config(MagicMock())
    built.engine = MagicMock()
    built.engine.dialect.name = "postgresql"
    assert built.listens_on_postgres() is True
    built.engine.dialect.name = "sqlite"
    assert built.listens_on_postgres() is False


def _sqlite_wiring() -> wiring.CodeMinionsWiring:
    from codemie.service.codeminions.channel.client import ChannelClient  # noqa: PLC0415
    from tests.codemie.sqlite_harness import constrained_sqlite_engine  # noqa: PLC0415

    engine = constrained_sqlite_engine()
    return wiring.CodeMinionsWiring(None, ChannelClient(UnavailableTransport()), wiring._no_address, engine=engine)


@pytest.mark.asyncio
async def test_revoked_stops_stop_one_swallows_the_expected_refusals_and_stops_as_revoked():
    from codemie.service.codeminions.sessions.errors import CodeMinionsUnavailable, SessionConflict, SessionNotFound
    from codemie.service.codeminions.sessions.refusals import Busy, Failed, Stopped
    from codemie.service.codeminions.sessions.service import STOP_REASON_REVOKED

    calls: list[tuple[str, str]] = []
    errors = iter([None, Busy, Stopped, Failed, SessionNotFound, CodeMinionsUnavailable, SessionConflict])

    async def stop(session_id, *, stop_reason):
        calls.append((session_id, stop_reason))
        error = next(errors)
        if error is not None:
            raise error("x")

    stops = wiring.RevokedStops(stop)
    for index in range(7):
        await stops.stop_one(f"s{index}")

    assert [c[1] for c in calls] == [STOP_REASON_REVOKED] * 7


def test_reconciler_gets_the_revoked_stops_over_the_session_service_stop():
    from codemie.service.codeminions.sessions.service import CodeMinionsSessionService  # noqa: PLC0415

    built = _sqlite_wiring()

    revoked = built.reconciler()._revoked

    assert isinstance(revoked, wiring.RevokedStops)  # dropped, the reconciler's revoked step returns at once
    assert revoked._stop.__func__ is CodeMinionsSessionService.stop
    assert revoked._stop.__self__._repo is built.sessions


@pytest.mark.asyncio
async def test_the_wiring_engine_runs_stop_intents_through_a_session_service_from_the_first_settle(monkeypatch):
    from codemie.service.codeminions.sessions.service import CodeMinionsSessionService  # noqa: PLC0415

    built = _sqlite_wiring()
    honoured: list[tuple[object, str]] = []

    async def honour(self, session_id):
        honoured.append((self._snapshots, session_id))

    monkeypatch.setattr(CodeMinionsSessionService, "honour_stop_intent", honour)

    await built.snapshots._honour_stop("s-1")

    assert honoured == [(built.snapshots, "s-1")]


@pytest.mark.asyncio
async def test_reconciler_carries_the_answers_sweep_that_applies_through_the_session_service():
    built = wiring.CodeMinionsWiring.from_config(MagicMock())
    service = MagicMock()
    service.apply_pending_answers = AsyncMock()
    built.session_service = MagicMock(return_value=service)

    reconciler = built.reconciler()

    assert reconciler._pending_answers is not None
    await reconciler._pending_answers.apply("s1")
    service.apply_pending_answers.assert_awaited_once_with("s1")
