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

"""The reconciler's two bridge slots: an empty one with the feature on is an error, logged once per wiring and not
memoised; the registered bridge fills both (AC5)."""

from __future__ import annotations

import pytest

from codemie.service.codeminions import feature, wiring
from codemie.service.codeminions.channel.client import ChannelClient, UnavailableTransport
from codemie.service.codeminions.sessions.reconcile import HistoryPairSweep
from tests.codemie.sqlite_harness import constrained_sqlite_engine


def _sqlite_wiring() -> wiring.CodeMinionsWiring:
    engine = constrained_sqlite_engine()
    return wiring.CodeMinionsWiring(None, ChannelClient(UnavailableTransport()), wiring._no_address, engine=engine)


@pytest.fixture
def errors(monkeypatch) -> list[str]:
    logged: list[str] = []
    monkeypatch.setattr(wiring.logger, "error", lambda message, *a, **k: logged.append(message))
    return logged


@pytest.fixture
def empty_slots(monkeypatch):
    monkeypatch.setattr(wiring, "_chat_stops_factory", None)
    monkeypatch.setattr(wiring, "_history_repairs_factory", None)


def test_empty_slots_with_the_feature_on_log_at_error_once_per_wiring(monkeypatch, errors, empty_slots):
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)
    built = _sqlite_wiring()

    first, second = built.reconciler(), built.reconciler()

    assert first._chat_stops is None and first._history_repairs is None
    assert second._chat_stops is None and second._history_repairs is None
    assert len([m for m in errors if "chat_stops" in m]) == 1
    assert len([m for m in errors if "history_repairs" in m]) == 1
    assert len(errors) == 2

    _sqlite_wiring().reconciler()
    assert len(errors) == 4  # a new wiring logs again


def test_an_empty_slot_is_not_memoised_and_filling_it_later_takes_effect(monkeypatch, errors, empty_slots):
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: True)
    built = _sqlite_wiring()
    built.reconciler()
    stops, sweep = object(), object()

    wiring.set_chat_stops_factory(lambda core: stops)
    wiring.set_history_repairs_factory(lambda core: sweep)
    filled = built.reconciler()

    assert filled._chat_stops is stops
    assert filled._history_repairs is sweep


def test_empty_slots_with_the_feature_off_log_nothing(monkeypatch, errors, empty_slots):
    monkeypatch.setattr(feature, "codeminions_enabled", lambda: False)

    reconciler = _sqlite_wiring().reconciler()

    assert reconciler._chat_stops is None and reconciler._history_repairs is None
    assert errors == []


def test_the_registered_bridge_fills_both_slots(errors):
    from codemie.service.codeminions_chat.registration import register  # noqa: PLC0415
    from codemie.service.codeminions_chat.wiring import DeletedChatStops  # noqa: PLC0415

    register()
    reconciler = _sqlite_wiring().reconciler()

    assert isinstance(reconciler._chat_stops, DeletedChatStops)
    assert isinstance(reconciler._history_repairs, HistoryPairSweep)
    assert errors == []
