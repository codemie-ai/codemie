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


"""AC8: the minion clock helper skews the minion modules, so a judgment made on the pod clock fails the tests."""

from __future__ import annotations

import importlib
from datetime import timedelta

import pytest

from tests.codemie.decision_clock import real_utcnow
from tests.codemie.service.codeminions.minion_clock import skew_pod_clock

_MINION_MODULES = (
    "codemie.rest_api.models.codeminions",
    "codemie.repository.codeminions_approval_repository",
    "codemie.service.codeminions.approvals",
)


@pytest.mark.parametrize("delta", [timedelta(days=1), timedelta(days=-1)])
def test_minion_clock_skews_minion_modules(monkeypatch: pytest.MonkeyPatch, delta: timedelta):
    skew_pod_clock(monkeypatch, delta)

    for name in _MINION_MODULES:
        skewed = importlib.import_module(name).utcnow()
        assert abs((skewed - (real_utcnow() + delta)).total_seconds()) < 5, name
