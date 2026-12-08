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


from __future__ import annotations

import uuid
from unittest.mock import MagicMock, PropertyMock, patch

import pytest
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult

from codemie.configs.llm_config import CostConfig
from codemie.core.router import NULL_ROUTER
from codemie.enterprise.langfuse import cost_callback as cc
from codemie.enterprise.langfuse.cost_callback import LangfuseCostCallback

COST = CostConfig(input=1.0, output=5.0, cache_read_input_token_cost=0.1, cache_creation_input_token_cost=1.25)


@pytest.fixture(autouse=True)
def _env():
    cc._warned.clear()
    with (
        patch.object(cc, "uses_litellm", return_value=False),
        patch("codemie.service.llm_service.router_factory.create_router", return_value=NULL_ROUTER),
        patch.object(cc, "logger") as log,
        patch.object(cc.llm_service, "get_model_cost", return_value=COST) as get_cost,
        patch.object(cc.llm_service, "get_all_llm_model_info", return_value=[]),
    ):
        yield {"log": log, "get_cost": get_cost}
    cc._warned.clear()


def make_cb(llm_model="m"):
    gen = MagicMock()
    handler = MagicMock()
    run_id = uuid.uuid4()
    handler._runs = {run_id: gen}
    return LangfuseCostCallback(handler, llm_model), gen, run_id


def result(info=None, usage=None, metadata=None, llm_output=None):
    msg = AIMessage(
        content="x",
        usage_metadata=usage or {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
        response_metadata=metadata or {},
    )
    return LLMResult(generations=[[ChatGeneration(message=msg, generation_info=info)]], llm_output=llm_output)


def test_non_streaming_headers_attached():
    cb, gen, rid = make_cb()
    headers = {"x-litellm-response-cost": "0.5", "x-litellm-response-cost-input": "0.1"}
    cb.on_llm_end(result({"headers": headers}), run_id=rid)
    gen.update.assert_called_once_with(cost_details={"total": 0.5, "input": 0.1})


def test_streaming_split(_env):
    cb, gen, rid = make_cb()
    usage = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    cb.on_llm_end(result({"litellm_cost": 0.9, "model": "sm"}, usage), run_id=rid)
    _env["get_cost"].assert_called_with("sm")
    details = gen.update.call_args.kwargs["cost_details"]
    assert details["total"] == 0.9
    assert set(details) == {"input", "output", "total"}


def test_whole_response_cache_hit():
    cb, gen, rid = make_cb()
    res = result({"x": 1}, llm_output={"cache_hit": True})
    cb.on_llm_end(res, run_id=rid)
    gen.update.assert_called_once_with(cost_details={"total": 0})
    assert "usage_metadata" not in res.generations[0][0].generation_info


def test_all_generations_proxy_cache_hit():
    cb, gen, rid = make_cb()
    res = result({"headers": {"x-litellm-cache-key": "k"}})
    cb.on_llm_end(res, run_id=rid)
    gen.update.assert_called_once_with(cost_details={"total": 0})
    assert "usage_metadata" not in res.generations[0][0].generation_info


def test_litellm_without_cost_warns(_env):
    cb, gen, rid = make_cb()
    cb.on_llm_end(result({"model": "lm", "headers": {"x-litellm-call-id": "1"}}), run_id=rid)
    gen.update.assert_not_called()
    assert "lm" in _env["log"].warning.call_args[0][0]


def test_uses_litellm_without_evidence_does_not_price(_env):
    cb, gen, rid = make_cb()
    with patch.object(cc, "uses_litellm", return_value=True):
        cb.on_llm_end(result({"model": "lm"}), run_id=rid)
    gen.update.assert_not_called()
    _env["get_cost"].assert_not_called()
    assert "lm" in _env["log"].warning.call_args[0][0]


def test_direct_path_prices_configured_model_when_response_has_none(_env):
    cb, gen, rid = make_cb("configured")
    cb.on_llm_end(result(None), run_id=rid)
    _env["get_cost"].assert_called_with("configured")
    assert gen.update.call_args.kwargs["cost_details"]["total"] == pytest.approx(100 * 1.0 + 10 * 5.0)


def test_direct_path_no_model_anywhere_uses_default_with_warning(_env):
    cb, gen, rid = make_cb(None)
    cb.on_llm_end(result(None), run_id=rid)
    _env["get_cost"].assert_called_with(None)
    gen.update.assert_called_once()
    assert _env["log"].warning.called


def test_direct_cost_none_means_usage_only(_env):
    _env["get_cost"].return_value = None
    cb, gen, rid = make_cb("zz")
    cb.on_llm_end(result(None), run_id=rid)
    gen.update.assert_not_called()
    assert "zz" in _env["log"].warning.call_args[0][0]


def test_direct_writes_usage_and_cost():
    cb, gen, rid = make_cb()
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000, "ephemeral_5m_input_tokens": 1000},
    }
    res = result({"model": "m"}, usage)
    cb.on_llm_end(res, run_id=rid)
    written = res.generations[0][0].generation_info["usage_metadata"]
    assert written["input"] == 50 and written["input_cache_creation"] == 1000
    assert res.generations[0][0].message.usage_metadata["input_tokens"] == 10050
    gen.update.assert_called_once()


def test_default_model_fallback_warns(_env):
    default_model = MagicMock(base_name="dflt", deployment_name="dflt", cost=COST)
    cb, gen, rid = make_cb("unknown")
    with (
        patch.object(cc.llm_service, "get_all_llm_model_info", return_value=[default_model]),
        patch.object(type(cc.llm_service), "default_llm_model", new_callable=PropertyMock, return_value="dflt"),
    ):
        cb.on_llm_end(result(None), run_id=rid)
    gen.update.assert_called_once()
    assert "unknown" in _env["log"].warning.call_args[0][0]


def test_router_routed_model_priced(_env):
    cb, gen, rid = make_cb("alias")
    router = MagicMock()
    router.routing_info.return_value = MagicMock(routed_model="x")
    cb.on_chat_model_start({}, [[]], run_id=rid, metadata={"_routing_ctx": (router, None)})
    with patch("codemie.core.router_chat_model.read_routing_ctx", return_value=(router, None)):
        cb.on_chat_model_start({}, [[]], run_id=rid, metadata={})
    cb.on_llm_end(result(None), run_id=rid)
    _env["get_cost"].assert_called_with("x")
    assert rid not in cb._pending


def test_router_routed_model_priced_for_streaming(_env):
    cb, gen, rid = make_cb("alias")
    router = MagicMock()
    router.routing_info.return_value = MagicMock(routed_model="x")
    with patch("codemie.core.router_chat_model.read_routing_ctx", return_value=(router, None)):
        cb.on_chat_model_start({}, [[]], run_id=rid, metadata={})
    cb.on_llm_end(result({"litellm_cost": 0.3}), run_id=rid)
    _env["get_cost"].assert_called_with("x")


def test_error_pops_stash():
    cb, _, rid = make_cb()
    cb._pending[rid] = (MagicMock(), None)
    cb.on_llm_error(RuntimeError("x"), run_id=rid)
    assert rid not in cb._pending


def test_missing_runs_degrades_with_single_warning(_env):
    cb = LangfuseCostCallback(object(), "m")
    rid = uuid.uuid4()
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000, "cache_creation": 1000},
    }
    for _ in range(2):
        res = result({"model": "m"}, usage)
        cb.on_llm_end(res, run_id=rid)
        assert res.generations[0][0].generation_info["usage_metadata"]["input"] == 50
    assert _env["log"].warning.call_count == 1


def test_never_raises():
    cb, _, rid = make_cb()
    cb.on_llm_end(object(), run_id=rid)


def _start(cb, run_id, model):
    cb.on_chat_model_start({}, [[]], run_id=run_id, invocation_params={"model": model})


def test_workflow_warnings_name_the_started_model_not_none(_env):
    """Workflows build the callback with llm_model=None; warnings must not collapse onto model=None."""
    cb = LangfuseCostCallback(object(), None)
    first, second = uuid.uuid4(), uuid.uuid4()
    _start(cb, first, "wf-a")
    _start(cb, second, "wf-b")
    cb.on_llm_end(result({"x": 1}, llm_output={"cache_hit": True}), run_id=first)
    cb.on_llm_end(result({"x": 1}, llm_output={"cache_hit": True}), run_id=second)
    messages = [c.args[0] for c in _env["log"].warning.call_args_list]
    assert len(messages) == 2
    assert "model=wf-a" in messages[0]
    assert "model=wf-b" in messages[1]


def test_catch_all_names_the_started_model(_env):
    cb, _gen, rid = make_cb(llm_model=None)
    _start(cb, rid, "wf-a")
    with patch.object(cb, "_process", side_effect=RuntimeError("boom")):
        cb.on_llm_end(result(), run_id=rid)
    assert "model=wf-a" in _env["log"].warning.call_args[0][0]


def test_routing_info_warning_names_the_started_model(_env):
    cb, _gen, rid = make_cb(llm_model=None)
    _start(cb, rid, "wf-a")
    with patch.object(cb, "_routed_model", side_effect=RuntimeError("boom")):
        cb.on_llm_end(result(), run_id=rid)
    messages = [c.args[0] for c in _env["log"].warning.call_args_list]
    assert any("routing_info failed" in m and "model=wf-a" in m for m in messages)
