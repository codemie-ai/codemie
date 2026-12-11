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

"""The copy mark and usage-so-far answers of the ledgers that have no spend-logs table to read.

The default and legacy adapters read the metric store, which has no uploader copy and no per-request
rows, so each answers "no mark" and "unavailable for every id" - never a pending promise.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest

from codemie.service.spend.default_ledger import DefaultSpendLedger
from codemie.service.spend.ledger import LedgerUsage, UsageSoFar, UsageState
from codemie.service.spend.legacy_ledger import LEGACY_MONEY_METRICS
from codemie.service.spend.routing import LLMCallClass
from tests.codemie.service.spend.test_default_ledger import _RowSetMetrics
from tests.codemie.service.spend.test_legacy_ledger import legacy_ledger

USAGE = LedgerUsage(input_tokens=1, output_tokens=2, cache_read_input_tokens=None, cache_creation_input_tokens=None)


def _default_ledger() -> DefaultSpendLedger:
    return DefaultSpendLedger(frozenset(LLMCallClass), _RowSetMetrics([]), metric_names=LEGACY_MONEY_METRICS)


class TestUsageSoFarInvariant:
    def test_rows_carries_figure_and_usage(self):
        answer = UsageSoFar.rows(Decimal("0.5"), USAGE)

        assert answer.state is UsageState.ROWS
        assert answer.figure == Decimal("0.5") and answer.usage == USAGE

    @pytest.mark.parametrize("state", [UsageState.NO_ROWS, UsageState.UNAVAILABLE])
    def test_a_figure_outside_rows_is_refused(self, state):
        with pytest.raises(ValueError):
            UsageSoFar(state=state, figure=Decimal("0"), usage=None)

    @pytest.mark.parametrize("state", [UsageState.NO_ROWS, UsageState.UNAVAILABLE])
    def test_usage_outside_rows_is_refused(self, state):
        with pytest.raises(ValueError):
            UsageSoFar(state=state, figure=None, usage=USAGE)

    def test_rows_without_a_figure_or_usage_is_refused(self):
        with pytest.raises(ValueError):
            UsageSoFar(state=UsageState.ROWS, figure=None, usage=USAGE)
        with pytest.raises(ValueError):
            UsageSoFar(state=UsageState.ROWS, figure=Decimal("1"), usage=None)

    def test_the_empty_states_carry_nothing(self):
        assert UsageSoFar.no_rows() == UsageSoFar(state=UsageState.NO_ROWS)
        assert UsageSoFar.unavailable() == UsageSoFar(state=UsageState.UNAVAILABLE)


class TestAdaptersWithoutASpendLogsTable:
    @pytest.mark.parametrize("build", [_default_ledger, lambda: legacy_ledger([])[0]], ids=["default", "legacy"])
    def test_no_copy_mark(self, build):
        assert asyncio.run(build().copied_through()) is None

    @pytest.mark.parametrize("build", [_default_ledger, lambda: legacy_ledger([])[0]], ids=["default", "legacy"])
    def test_usage_so_far_is_unavailable_for_every_id(self, build):
        answers = asyncio.run(build().usage_so_far(["q-1", "q-2"]))

        assert answers == {"q-1": UsageSoFar.unavailable(), "q-2": UsageSoFar.unavailable()}
