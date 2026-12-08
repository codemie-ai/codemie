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

"""A pod clock set off from the real one, for tests that prove a rule follows the database clock.

The areas judged on the database clock: decision expiry (conversation decisions) and conversation turn liveness
(heartbeat stamps and staleness). ``skew_pod_clock`` patches every ``utcnow`` their code could read, so a judgment
that still used the pod clock would see a time a day away from the database's and fail the test.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

_MODULES = (
    "codemie.rest_api.models.conversation_decision",
    "codemie.repository.conversation_decision_repository",
    "codemie.service.conversation.decisions",
    "codemie.service.conversation.assistant_turns",
)

# The two skews every clock test runs under: the pod a day ahead and a day behind.
SKEWS = [pytest.param(timedelta(days=1), id="pod-ahead"), pytest.param(timedelta(days=-1), id="pod-behind")]


def real_utcnow() -> datetime:
    """The real time as naive UTC, unaffected by the skew."""
    return datetime.now(UTC).replace(tzinfo=None)


def skew_pod_clock(monkeypatch: pytest.MonkeyPatch, delta: timedelta) -> None:
    """Every ``utcnow`` of the database-clock code returns the real time plus ``delta``."""
    for module in _MODULES:
        monkeypatch.setattr(f"{module}.utcnow", lambda: real_utcnow() + delta, raising=False)
