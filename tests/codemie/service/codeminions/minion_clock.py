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


"""The pod clock set off from the real one, for the minion modules.

Main's ``tests.codemie.decision_clock`` skews only the generic conversation modules. ``skew_pod_clock`` here runs it
and also patches ``utcnow`` in the minion modules, so a minion judgment still made on the pod clock fails the test.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from tests.codemie import decision_clock
from tests.codemie.decision_clock import SKEWS, real_utcnow

__all__ = ["SKEWS", "real_utcnow", "skew_pod_clock", "skew_suspend_clock"]

_MINION_MODULES = (
    "codemie.rest_api.models.codeminions",
    "codemie.repository.codeminions_approval_repository",
    "codemie.service.codeminions.approvals",
)

_SUSPEND_MODULES = (
    "codemie.repository.codeminions_session_repository",
    "codemie.repository.codeminions_outbox_repository",
)


def skew_pod_clock(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    """Every ``utcnow`` of the decision and minion code returns the real time plus ``delta``."""
    decision_clock.skew_pod_clock(monkeypatch, delta)
    for module in _MINION_MODULES:
        monkeypatch.setattr(f"{module}.utcnow", lambda: real_utcnow() + delta, raising=False)


def skew_suspend_clock(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    """``skew_pod_clock``, and the suspend's own stamps too: the session store (``taken_at``, ``state_since``) and
    the outbox store read the same skewed ``utcnow``."""
    skew_pod_clock(monkeypatch, delta)
    for module in _SUSPEND_MODULES:
        monkeypatch.setattr(f"{module}.utcnow", lambda: real_utcnow() + delta)
