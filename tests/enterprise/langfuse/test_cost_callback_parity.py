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


"""Parity with TokensCalculationCallback, spend isolation and callback order (AC6, AC7, AC11, AC13)."""

from __future__ import annotations

import asyncio
import copy
import uuid
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult, LLMResult

from codemie.agents.callbacks import tokens_callback as tc
from codemie.agents.callbacks.tokens_callback import TokensCalculationCallback
from codemie.configs.llm_config import CostConfig
from codemie.core.router import NULL_ROUTER
from codemie.core.routing_info import RoutingInfo
from codemie.enterprise.langfuse import cost_callback as cc
from codemie.enterprise.langfuse.cost_callback import LangfuseCostCallback

COST = CostConfig(input=1.0, output=5.0, cache_read_input_token_cost=0.1, cache_creation_input_token_cost=1.25)
USAGE = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
ANTHROPIC = {
    "input_tokens": 10050,
    "output_tokens": 20,
    "total_tokens": 10070,
    "input_token_details": {"cache_read": 9000, "cache_creation": 1000},
}
CACHE_ONLY = {
    "input_tokens": 0,
    "output_tokens": 0,
    "total_tokens": 0,
    "input_token_details": {"cache_read": 9000, "cache_creation": 1000},
}
ANTHROPIC_EPHEMERAL = {
    "input_tokens": 10050,
    "output_tokens": 20,
    "total_tokens": 10070,
    "input_token_details": {
        "cache_read": 9000,
        "cache_creation": 0,
        "ephemeral_5m_input_tokens": 1000,
        "ephemeral_1h_input_tokens": 0,
    },
}


def make_result(info=None, usage=USAGE, metadata=None, llm_output=None):
    def factory() -> LLMResult:
        msg = AIMessage(content="x", usage_metadata=copy.deepcopy(usage), response_metadata=dict(metadata or {}))
        return LLMResult(
            generations=[[ChatGeneration(message=msg, generation_info=copy.deepcopy(info))]],
            llm_output=copy.deepcopy(llm_output),
        )

    return factory


def routed_stash(model: str):
    router = MagicMock()
    router.routing_info.return_value = RoutingInfo(routed_model=model)
    router.extract_classifier_usage.return_value = None
    return router, None


@pytest.fixture
def env():
    cc._warned.clear()
    with (
        patch.object(cc.llm_service, "get_model_cost", return_value=COST) as get_cost,
        patch.object(cc.llm_service, "get_all_llm_model_info", return_value=[]),
        patch("codemie.service.llm_service.router_factory.create_router", return_value=NULL_ROUTER),
        patch.object(cc, "uses_litellm", return_value=False),
        patch.object(tc, "uses_litellm", return_value=False),
        patch.object(cc, "logger") as log,
    ):
        yield {"get_cost": get_cost, "log": log}
    cc._warned.clear()


def run_spend(factory, llm_model, stash=None):
    cb = TokensCalculationCallback("req", llm_model)
    rid = uuid.uuid4()
    if stash:
        cb._pending[rid] = stash
    with (
        patch.object(tc, "config") as conf,
        patch.object(tc.request_summary_manager, "update_llm_run") as update,
    ):
        conf.LLM_PROXY_ENABLED = True
        conf.LLM_PROXY_TRACK_USAGE = True
        asyncio.run(cb.on_llm_end(factory(), run_id=rid))
    return update


def run_ours(factory, llm_model, stash=None):
    gen = MagicMock()
    handler = MagicMock()
    rid = uuid.uuid4()
    handler._runs = {rid: gen}
    cb = LangfuseCostCallback(handler, llm_model)
    if stash:
        cb._pending[rid] = stash
    cb.on_llm_end(factory(), run_id=rid)
    return gen


def costs_for(env, fn):
    env["get_cost"].reset_mock()
    fn()
    return [c.args[0] if c.args else None for c in env["get_cost"].call_args_list]


DIRECT_CASES = {
    "direct_anthropic": (make_result({"model": "claude"}, ANTHROPIC), "cfg", None),
    "direct_anthropic_ephemeral": (make_result({"model": "claude"}, ANTHROPIC_EPHEMERAL), "cfg", None),
    "no_model": (make_result(None), "configured", None),
    "router_resolved": (make_result({"model": "alias"}), "alias", routed_stash("routed-x")),
    "default_model_fallback": (make_result({"model": "mystery"}), "mystery", None),
    "cache_only": (make_result({"model": "claude"}, CACHE_ONLY), "cfg", None),
}


@pytest.mark.parametrize("name", list(DIRECT_CASES))
def test_direct_parity_same_model_and_total(env, name):
    factory, llm_model, stash = DIRECT_CASES[name]
    spend_update = []
    spend_models = costs_for(env, lambda: spend_update.append(run_spend(factory, llm_model, stash)))
    ours = []
    ours_models = costs_for(env, lambda: ours.append(run_ours(factory, llm_model, stash)))
    assert spend_models == ours_models
    spend_money = spend_update[0].call_args.kwargs["llm_run"].money_spent
    assert ours[0].update.call_args.kwargs["cost_details"]["total"] == pytest.approx(spend_money)


def test_direct_anthropic_ephemeral_write_cost_matches_spend(env):
    factory = make_result({"model": "claude"}, ANTHROPIC_EPHEMERAL)
    spend_run = run_spend(factory, "claude").call_args.kwargs["llm_run"]
    cost = run_ours(factory, "claude").update.call_args.kwargs["cost_details"]
    assert cost["input_cache_creation"] == pytest.approx(1000 * 1.25)
    assert spend_run.cached_tokens_creation_cost == pytest.approx(cost["input_cache_creation"])
    assert cost["total"] == pytest.approx(spend_run.money_spent)


def test_router_resolved_model_is_what_gets_priced(env):
    factory, llm_model, stash = DIRECT_CASES["router_resolved"]
    models = costs_for(env, lambda: run_ours(factory, llm_model, stash))
    assert models == ["routed-x"]


LITELLM_CASES = {
    "header": make_result({"headers": {"x-litellm-response-cost": "0.5"}}),
    "streaming": make_result({"litellm_cost": 0.9, "model": "m"}),
}


@pytest.mark.parametrize("name", list(LITELLM_CASES))
def test_litellm_parity_same_source(env, name):
    factory = LITELLM_CASES[name]
    spend = run_spend(factory, "m")
    ours = run_ours(factory, "m")
    spend_money = spend.call_args.kwargs["llm_run"].money_spent
    assert ours.update.call_args.kwargs["cost_details"]["total"] == spend_money


@pytest.mark.parametrize(
    "factory",
    [
        make_result({"x": 1}, llm_output={"cache_hit": True}),
        make_result({"headers": {"x-litellm-cache-key": "k"}}),
    ],
    ids=["whole_response", "per_generation"],
)
def test_cache_hit_parity(env, factory):
    spend = run_spend(factory, "m")
    ours = run_ours(factory, "m")
    spend.assert_not_called()
    ours.update.assert_called_once()
    assert ours.update.call_args.kwargs["cost_details"] == {"total": 0}


# AC6 -------------------------------------------------------------------------------------


def test_ac6_no_model_prices_configured_llm_model(env):
    run_ours(make_result(None), "configured")
    env["get_cost"].assert_called_with("configured")


def test_ac6_workflow_node_prices_model_captured_at_chat_model_start(env):
    gen = MagicMock()
    handler = MagicMock()
    rid = uuid.uuid4()
    handler._runs = {rid: gen}
    cb = LangfuseCostCallback(handler, None)
    cb.on_chat_model_start({}, [[]], run_id=rid, invocation_params={"model": "node-model"})
    cb.on_llm_end(make_result(None)(), run_id=rid)
    env["get_cost"].assert_called_with("node-model")


def test_ac6_started_model_not_leaked_across_runs(env):
    cb = LangfuseCostCallback(MagicMock(), None)
    rid = uuid.uuid4()
    cb.on_chat_model_start({}, [[]], run_id=rid, invocation_params={"model_name": "m"})
    cb.on_llm_error(RuntimeError("x"), run_id=rid)
    assert rid not in cb._started_models


def test_ac6_default_model_fallback_warns_once_with_price(env):
    default = MagicMock(base_name="dflt", deployment_name="dflt", cost=COST)
    with (
        patch.object(cc.llm_service, "get_all_llm_model_info", return_value=[default]),
        patch.object(type(cc.llm_service), "default_llm_model", new_callable=lambda: property(lambda self: "dflt")),
    ):
        gen = run_ours(make_result({"model": "mystery"}), "mystery")
    assert gen.update.call_args.kwargs["cost_details"]["total"] == pytest.approx(100 * 1.0 + 10 * 5.0)
    assert env["log"].warning.call_count == 1
    assert "mystery" in env["log"].warning.call_args[0][0]


def test_ac6_no_cost_config_gives_no_cost_keys_and_warning(env):
    env["get_cost"].return_value = None
    gen = run_ours(make_result({"model": "ghost"}), "ghost")
    gen.update.assert_not_called()
    assert "ghost" in env["log"].warning.call_args[0][0]


# AC7 -------------------------------------------------------------------------------------


def test_ac7_usage_metadata_not_mutated_and_spend_unchanged(env):
    factory = make_result({"model": "claude"}, ANTHROPIC)
    baseline = run_spend(factory, "claude").call_args.kwargs["llm_run"]

    result = factory()
    before = copy.deepcopy(result.generations[0][0].message.usage_metadata)
    gen = MagicMock()
    handler = MagicMock()
    rid = uuid.uuid4()
    handler._runs = {rid: gen}
    LangfuseCostCallback(handler, "claude").on_llm_end(result, run_id=rid)
    assert result.generations[0][0].message.usage_metadata == before

    with_ours = run_spend(factory, "claude").call_args.kwargs["llm_run"]
    for field in ("input_tokens", "output_tokens", "cached_tokens", "money_spent", "cached_tokens_money_spent"):
        assert getattr(with_ours, field) == getattr(baseline, field)


# AC11 ------------------------------------------------------------------------------------


def test_ac11_litellm_without_cost_gives_no_update_and_warning(env):
    gen = run_ours(make_result({"model": "lm", "headers": {"x-litellm-call-id": "1"}}), "lm")
    gen.update.assert_not_called()
    assert "lm" in env["log"].warning.call_args[0][0]


# Order -----------------------------------------------------------------------------------


class Fake(BaseChatModel):
    @property
    def _llm_type(self) -> str:
        return "fake"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        msg = AIMessage(content="ok", usage_metadata=USAGE, response_metadata={"model": "m"})
        return ChatResult(generations=[ChatGeneration(message=msg, generation_info={})])


def _order_callbacks(order: list[str]):
    class Cost(LangfuseCostCallback):
        def on_llm_end(self, response, **kwargs):
            order.append("cost")
            super().on_llm_end(response, **kwargs)

    class Spend(BaseCallbackHandler):
        run_inline = True

        def on_llm_end(self, response, **kwargs):
            order.append("spend")

    class Langfuse(BaseCallbackHandler):
        def on_llm_end(self, response, **kwargs):
            order.append("langfuse")

    return Cost(MagicMock(_runs={}), "m"), Spend(), Langfuse()


def test_order_sync_manager(env):
    order: list[str] = []
    cost, spend, langfuse = _order_callbacks(order)
    Fake(callbacks=[spend]).invoke("hi", config={"callbacks": [cost, langfuse]})
    # The sync manager walks inheritable handlers (cost, langfuse) before model-local ones (spend):
    # list order, so cost still runs before Langfuse, which is the only ordering the callback needs.
    assert sorted(order) == ["cost", "langfuse", "spend"]
    assert order.index("cost") < order.index("langfuse")


@pytest.mark.asyncio
async def test_order_async_manager(env):
    order: list[str] = []
    cost, spend, langfuse = _order_callbacks(order)
    await Fake(callbacks=[spend]).ainvoke("hi", config={"callbacks": [cost, langfuse]})
    assert order == ["cost", "spend", "langfuse"]


def run_ours_error(factory, llm_model):
    gen = MagicMock()
    handler = MagicMock()
    rid = uuid.uuid4()
    handler._runs = {rid: gen}
    cb = LangfuseCostCallback(handler, llm_model)
    cb.on_chat_model_start({}, [[]], run_id=rid, invocation_params={"model": llm_model})
    cb.on_llm_error(RuntimeError("stream broke"), run_id=rid, response=factory())
    return gen, cb, rid


def test_failed_call_is_not_priced_and_state_is_cleaned_up(env):
    # Langfuse's own handler writes cost_details={"total": 0} after this one, so pricing here would be lost.
    gen, cb, rid = run_ours_error(make_result({"model": "claude"}, ANTHROPIC_EPHEMERAL), "cfg")
    gen.update.assert_not_called()
    assert rid not in cb._pending and rid not in cb._started_models
    env["log"].warning.assert_not_called()


def test_failed_call_without_response_cleans_up(env):
    cb = LangfuseCostCallback(MagicMock(), "cfg")
    rid = uuid.uuid4()
    cb.on_chat_model_start({}, [[]], run_id=rid, invocation_params={"model": "cfg"})
    cb.on_llm_error(RuntimeError("x"), run_id=rid)
    assert rid not in cb._started_models
