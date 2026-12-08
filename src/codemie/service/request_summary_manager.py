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

import functools
import threading
from datetime import datetime, timezone
from typing import Dict
from typing import List, Optional

from pydantic import BaseModel, Field

from codemie.configs import logger
from codemie.core.models import UserEntity, TokensUsage
from codemie.core.headroom_savings import HeadroomSavings
from codemie.core.routing_info import RoutingInfo


class LLMRun(BaseModel):
    run_id: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int = 0
    cache_creation_tokens: int = 0
    # AD-28 rule 1: `None` means *not settled* - not specifically pending. Which unsettled
    # state that is gets decided once, from ledger readiness, at presentation (`calculate`
    # below) - a second boolean here would be a second place to derive the same state.
    money_spent: float | None = None
    cached_tokens_money_spent: float = 0.0
    cached_tokens_creation_cost: float = 0.0
    llm_model: str
    routing: RoutingInfo | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class RequestSummary(BaseModel):
    request_id: str
    llm_runs: List[LLMRun] = []
    headroom_events: list[HeadroomSavings] = []
    project_name: Optional[str] = None
    user: Optional[UserEntity] = None
    tokens_usage: Optional[TokensUsage] = None

    def calculate(self):
        total_input_tokens = sum(run.input_tokens for run in self.llm_runs)
        total_output_tokens = sum(run.output_tokens for run in self.llm_runs)
        total_cached_tokens = sum(run.cached_tokens for run in self.llm_runs)
        total_cache_creation_tokens = sum(run.cache_creation_tokens for run in self.llm_runs)

        # AD-28 rule 2: a run costs `None` while unsettled, so summing every run
        # unconditionally raises TypeError on the first one. Sum only the settled runs -
        # a truthful partial - and remember whether any run was left out of it.
        settled_runs = [run for run in self.llm_runs if run.money_spent is not None]
        total_money_spent = sum(run.money_spent for run in settled_runs)
        any_run_unsettled = len(settled_runs) < len(self.llm_runs)

        total_cached_tokens_money_spent = sum(run.cached_tokens_money_spent for run in self.llm_runs)
        total_cached_tokens_creation_money_spent = sum(run.cached_tokens_creation_cost for run in self.llm_runs)

        per_run_routings = [run.routing for run in self.llm_runs if run.routing is not None]
        # lambda b.merged_over(a): b (later run) wins over a (earlier accumulator) for scalar
        # fields, so the last non-None value in the run list wins — matching the old reversed()
        # behaviour and the spec requirement.
        routing = functools.reduce(lambda a, b: b.merged_over(a), per_run_routings, RoutingInfo())

        headroom = functools.reduce(lambda a, b: a.merged(b), self.headroom_events) if self.headroom_events else None

        self.tokens_usage = TokensUsage(
            input_tokens=total_input_tokens,
            output_tokens=total_output_tokens,
            cached_tokens=total_cached_tokens,
            cache_creation_tokens=total_cache_creation_tokens,
            money_spent=total_money_spent,
            cached_tokens_money_spent=total_cached_tokens_money_spent,
            cached_tokens_creation_money_spent=total_cached_tokens_creation_money_spent,
            routing=routing if not routing.is_empty() else None,
            # AD-28 rule 3b: an unsettled run is `pending` while its ledger is activated and
            # `unavailable` while it is not - a distinction driven by `LedgerCoverage.activated`
            # (coverage.py), not a per-read guess. That signal is not yet reachable from this
            # in-memory call site (it lives behind the LiteLLM adapter, not built yet), so
            # `pending` is used here as the correct state for the case this is exercised by
            # today - a streamed chat call whose cost has not landed (AD-22) - pending open
            # question: wire `money_spent_unavailable` once a synchronous readiness read exists.
            money_spent_pending=any_run_unsettled,
            headroom=headroom,
        )

        logger.debug(
            f"Calculate LLM Costs. Request: {self.request_id}, "
            f"Input tokens: {total_input_tokens}, Output tokens: {total_output_tokens}, "
            f"Cached tokens: {total_cached_tokens}, Total cost: ${total_money_spent:.6f}, "
            f"Cached cost: ${total_cached_tokens_money_spent:.6f}"
            f"Cache creation cost: ${total_cached_tokens_creation_money_spent:.6f}",
        )


class RequestSummaryManager:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(RequestSummaryManager, cls).__new__(cls)
                    cls._instance._initialize()
        return cls._instance

    def _initialize(self):
        self.request_summaries: Dict[str, RequestSummary] = {}

    def create_request_summary(
        self, request_id: str, project_name: Optional[str] = None, user: Optional[UserEntity] = None
    ) -> RequestSummary:
        if request_id in self.request_summaries:
            return self.request_summaries[request_id]
        else:
            new_summary = RequestSummary(request_id=request_id, project_name=project_name, user=user)
            self.request_summaries[request_id] = new_summary
            return new_summary

    def update_llm_run(self, request_id: str, llm_run: LLMRun):
        if request_id not in self.request_summaries:
            self.create_request_summary(request_id)
        existing_runs = self.request_summaries[request_id].llm_runs
        for i, run in enumerate(existing_runs):
            if run.run_id == llm_run.run_id:
                existing_runs[i] = llm_run
                break
        else:
            existing_runs.append(llm_run)

    def add_headroom(self, request_id: str, savings: HeadroomSavings):
        """Record one Headroom compression event for the request; events are summed in `calculate()`."""
        if request_id not in self.request_summaries:
            self.create_request_summary(request_id)
        self.request_summaries[request_id].headroom_events.append(savings)

    def get_summary(self, request_id: str) -> RequestSummary | None:
        summary = self.request_summaries.get(request_id, None)
        if summary:
            summary.calculate()
            return summary
        return None

    def clear_summary(self, request_id: str):
        if request_id in self.request_summaries:
            del self.request_summaries[request_id]


# Singleton instance
request_summary_manager = RequestSummaryManager()
