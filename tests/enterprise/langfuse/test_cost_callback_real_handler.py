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


"""Real langfuse CallbackHandler tests; they also detect drift in langfuse internals."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langfuse import Langfuse
from langfuse._client.resource_manager import LangfuseResourceManager
from langfuse.langchain import CallbackHandler
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from codemie.configs.llm_config import CostConfig
from codemie.core.router import NULL_ROUTER
from codemie.enterprise.langfuse import cost_callback as cc
from codemie.enterprise.langfuse.cost_callback import LangfuseCostCallback

COST = CostConfig(
    input=1.0,
    output=5.0,
    cache_read_input_token_cost=0.1,
    cache_creation_input_token_cost=1.25,
    input_cost_per_token_batches=0.5,
)

ANTHROPIC_USAGE = {
    "input_tokens": 10050,
    "output_tokens": 20,
    "total_tokens": 10070,
    "input_token_details": {"cache_read": 9000, "ephemeral_5m_input_tokens": 1000},
}
BEDROCK_USAGE = {
    "input_tokens": 50,
    "output_tokens": 20,
    "total_tokens": 70,
    "input_token_details": {"cache_read": 9000, "cache_creation": 1000},
}


class FakeChat(BaseChatModel):
    usage: dict | None = None
    info: dict | None = None
    metadata_: dict | None = None
    out: dict | None = None

    @property
    def _llm_type(self) -> str:
        return "fake"

    def _result(self) -> ChatResult:
        msg = AIMessage(content="ok", usage_metadata=self.usage, response_metadata=self.metadata_ or {})
        return ChatResult(
            generations=[ChatGeneration(message=msg, generation_info=dict(self.info or {}))], llm_output=self.out
        )

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._result()

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        return self._result()

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        chunk = AIMessageChunk(content="ok", usage_metadata=self.usage, response_metadata=self.metadata_ or {})
        yield ChatGenerationChunk(message=chunk, generation_info=dict(self.info or {}))

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        for c in self._stream(messages):
            yield c


@pytest.fixture
def lf():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    client = Langfuse(public_key="pk-test", secret_key="sk-test", host="http://127.0.0.1:9", tracer_provider=provider)
    handler = CallbackHandler(public_key="pk-test")
    cc._warned.clear()
    with (
        patch.object(cc, "uses_litellm", return_value=False),
        patch("codemie.service.llm_service.router_factory.create_router", return_value=NULL_ROUTER),
        patch.object(cc.llm_service, "get_model_cost", return_value=COST),
        patch.object(cc.llm_service, "get_all_llm_model_info", return_value=[]),
    ):
        yield handler, exporter
    client.shutdown()
    LangfuseResourceManager._instances.pop("pk-test", None)
    cc._warned.clear()


def generation_attrs(exporter) -> dict[str, Any]:
    spans = [s for s in exporter.get_finished_spans() if s.attributes.get("langfuse.observation.type") == "generation"]
    assert len(spans) == 1
    attrs = spans[0].attributes
    out = {}
    for key in ("cost_details", "usage_details"):
        raw = attrs.get(f"langfuse.observation.{key}")
        out[key] = json.loads(raw) if raw else None
    return out


async def run_async(model, handler, with_cost=True, model_name="m"):
    callbacks = [LangfuseCostCallback(handler, model_name), handler] if with_cost else [handler]
    await model.ainvoke("hi", config={"callbacks": callbacks})


HEADERS = {
    "x-litellm-response-cost": "0.5",
    "x-litellm-response-cost-input": "0.1",
    "x-litellm-response-cost-output": "0.2",
    "x-litellm-response-cost-cache-read": "0.01",
    "x-litellm-response-cost-cache-creation": "0.02",
}


@pytest.mark.asyncio
async def test_ac1_headers_async(lf):
    handler, exporter = lf
    model = FakeChat(usage={"input_tokens": 100, "output_tokens": 5, "total_tokens": 105}, info={"headers": HEADERS})
    await run_async(model, handler)
    cost = generation_attrs(exporter)["cost_details"]
    assert cost == pytest.approx(
        {"total": 0.5, "input": 0.07, "output": 0.2, "input_cache_read": 0.01, "input_cache_creation": 0.02}
    )


def test_ac1_headers_sync_and_missing_component_absent(lf):
    handler, exporter = lf
    headers = {k: v for k, v in HEADERS.items() if not k.endswith("cache-creation")}
    model = FakeChat(usage={"input_tokens": 100, "output_tokens": 5, "total_tokens": 105}, info={"headers": headers})
    model.invoke("hi", config={"callbacks": [LangfuseCostCallback(handler, "m"), handler]})
    cost = generation_attrs(exporter)["cost_details"]
    assert "input_cache_creation" not in cost
    assert cost["total"] == 0.5


@pytest.mark.asyncio
async def test_ac2_components_not_summing_no_extra_keys(lf):
    handler, exporter = lf
    headers = {
        **HEADERS,
        "x-litellm-response-cost-reasoning": "0.3",
        "x-litellm-response-cost-tool-usage": "0.04",
        "x-litellm-response-cost-original": "0.9",
        "x-litellm-response-cost-discount-amount": "0.1",
        "x-litellm-response-cost-margin-amount": "0.05",
    }
    model = FakeChat(usage={"input_tokens": 100, "output_tokens": 5, "total_tokens": 105}, info={"headers": headers})
    await run_async(model, handler)
    cost = generation_attrs(exporter)["cost_details"]
    assert cost["total"] == 0.5
    assert cost["output_reasoning"] == 0.3 and cost["tool_usage"] == 0.04
    assert set(cost) == {
        "total",
        "input",
        "output",
        "input_cache_read",
        "input_cache_creation",
        "output_reasoning",
        "tool_usage",
    }


@pytest.mark.asyncio
async def test_ac3_streaming_split(lf):
    handler, exporter = lf
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000, "cache_creation": 1000},
    }
    model = FakeChat(usage=usage, info={"litellm_cost": 0.9})
    async for _ in model.astream("hi", config={"callbacks": [LangfuseCostCallback(handler, "m"), handler]}):
        pass
    attrs = generation_attrs(exporter)
    assert attrs["cost_details"]["total"] == 0.9
    assert {"input", "output", "input_cache_read", "input_cache_creation"} <= set(attrs["cost_details"])
    assert attrs["usage_details"]["input_cache_creation"] == 1000


@pytest.mark.asyncio
async def test_streaming_cache_write_from_final_chunk_reaches_usage_and_cost(lf):
    """llm_output is None on a stream: the write count stashed in generation_info is the only source."""
    handler, exporter = lf
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000},
    }
    model = FakeChat(usage=usage, info={"litellm_cost": 0.9, "litellm_cache_write_tokens": 1000}, out=None)
    async for _ in model.astream("hi", config={"callbacks": [LangfuseCostCallback(handler, "m"), handler]}):
        pass
    attrs = generation_attrs(exporter)
    assert attrs["usage_details"]["input"] == 50
    assert attrs["usage_details"]["input_cache_read"] == 9000
    assert attrs["usage_details"]["input_cache_creation"] == 1000
    cost = attrs["cost_details"]
    assert cost["total"] == 0.9
    assert cost["input_cache_creation"] > 0
    assert {"input", "output", "input_cache_read", "input_cache_creation"} <= set(cost)
    assert sum(v for k, v in cost.items() if k != "total") == pytest.approx(0.9)


@pytest.mark.asyncio
@pytest.mark.parametrize("cost", [None, CostConfig(input=1.0, output=5.0)])
async def test_ac3_streaming_missing_price_total_only(lf, cost):
    handler, exporter = lf
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000, "cache_creation": 1000},
    }
    model = FakeChat(usage=usage, info={"litellm_cost": 0.9})
    with patch.object(cc.llm_service, "get_model_cost", return_value=cost):
        async for _ in model.astream("hi", config={"callbacks": [LangfuseCostCallback(handler, "m"), handler]}):
            pass
    attrs = generation_attrs(exporter)
    assert attrs["cost_details"] == {"total": 0.9}
    assert attrs["usage_details"]["input_cache_read"] == 9000


@pytest.mark.asyncio
async def test_ac4_anthropic(lf):
    handler, exporter = lf
    model = FakeChat(usage=ANTHROPIC_USAGE, metadata_={"model": "m"})
    await run_async(model, handler)
    attrs = generation_attrs(exporter)
    usage = attrs["usage_details"]
    assert usage["input"] == 50 and usage["input_cache_read"] == 9000
    assert usage["input_cache_creation"] == 1000 and usage["output"] == 20
    from codemie.core.utils import calculate_token_cost

    total, _, write_cost = calculate_token_cost("m", COST, 10050, 20, 9000, 1000)
    assert attrs["cost_details"]["total"] == total
    assert attrs["cost_details"]["input_cache_creation"] == write_cost


@pytest.mark.asyncio
async def test_ac5_bedrock(lf):
    handler, exporter = lf
    model = FakeChat(usage=BEDROCK_USAGE, metadata_={"model": "m"})
    await run_async(model, handler)
    usage = generation_attrs(exporter)["usage_details"]
    assert usage["input"] == 50
    assert usage["input_cache_read"] == 9000 and usage["input_cache_creation"] == 1000


@pytest.mark.asyncio
async def test_ac10_no_cache_tokens_usage_identical_to_without_callback(lf):
    handler, exporter = lf
    usage = {"input_tokens": 100, "output_tokens": 5, "total_tokens": 105}
    model = FakeChat(usage=usage, metadata_={"model": "m"})
    await run_async(model, handler, with_cost=True)
    with_cb = generation_attrs(exporter)["usage_details"]
    exporter.clear()
    await run_async(model, handler, with_cost=False)
    assert generation_attrs(exporter)["usage_details"] == with_cb


@pytest.mark.asyncio
async def test_ac10_no_usage_metadata_key_written(lf):
    handler, exporter = lf
    seen = {}

    class Spy(LangfuseCostCallback):
        def on_llm_end(self, response, **kwargs):
            super().on_llm_end(response, **kwargs)
            seen["info"] = response.generations[0][0].generation_info

    model = FakeChat(usage={"input_tokens": 100, "output_tokens": 5, "total_tokens": 105}, metadata_={"model": "m"})
    await model.ainvoke("hi", config={"callbacks": [Spy(handler, "m"), handler]})
    assert "usage_metadata" not in (seen["info"] or {})


@pytest.mark.asyncio
async def test_ac12_litellm_cache_write_split(lf):
    handler, exporter = lf
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000},
    }
    model = FakeChat(
        usage=usage,
        info={"headers": HEADERS},
        out={"token_usage": {"cache_creation_input_tokens": 1000}},
    )
    await run_async(model, handler)
    u = generation_attrs(exporter)["usage_details"]
    assert u["input"] == 50 and u["input_cache_creation"] == 1000 and u["input_cache_read"] == 9000


@pytest.mark.asyncio
async def test_ac12_litellm_without_write_count_left_as_today(lf):
    handler, exporter = lf
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000},
    }
    model = FakeChat(usage=usage, info={"headers": HEADERS})
    await run_async(model, handler)
    with_cb = generation_attrs(exporter)["usage_details"]
    exporter.clear()
    await run_async(model, handler, with_cost=False)
    assert generation_attrs(exporter)["usage_details"] == with_cb


@pytest.mark.asyncio
async def test_ac9_stub_handler_without_runs(lf):
    handler, exporter = lf
    model = FakeChat(usage=ANTHROPIC_USAGE, metadata_={"model": "m"})
    with patch.object(cc, "logger") as log:
        await model.ainvoke("hi", config={"callbacks": [LangfuseCostCallback(object(), "m"), handler]})
    attrs = generation_attrs(exporter)
    assert attrs["usage_details"]["input_cache_creation"] == 1000
    assert attrs["cost_details"] is None
    assert log.warning.call_count == 1


class FailingChat(FakeChat):
    """Raises after its usage arrived, as a direct-provider stream that breaks mid-way does."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError("stream broke")

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        raise RuntimeError("stream broke")


@pytest.mark.asyncio
async def test_failed_call_exports_zero_cost_and_leaves_no_state(lf):
    """Langfuse's handler writes total 0 on error; our callback must neither fight it nor leak run state."""
    handler, exporter = lf
    cost_cb = LangfuseCostCallback(handler, "m")
    model = FailingChat(usage=ANTHROPIC_USAGE, metadata_={"model": "m"})
    with pytest.raises(RuntimeError, match="stream broke"):
        await model.ainvoke("hi", config={"callbacks": [cost_cb, handler]})
    assert generation_attrs(exporter)["cost_details"] == {"total": 0}
    assert not cost_cb._pending and not cost_cb._started_models


# LiteLLM 1.99.2 breakdown for claude-sonnet-4-5: 50 uncached, 9000 cache-read, 1000 cache-write input
# tokens and 20 output tokens. LiteLLM's input header is the whole prompt cost (cache parts included).
LITELLM_BREAKDOWN_HEADERS = {
    "x-litellm-response-cost": "0.0069",
    "x-litellm-response-cost-input": "0.0066",
    "x-litellm-response-cost-output": "0.0003",
    "x-litellm-response-cost-cache-read": "0.0027",
    "x-litellm-response-cost-cache-creation": "0.00375",
}


@pytest.mark.asyncio
async def test_litellm_input_line_excludes_cache_cost_and_lines_add_up_to_total(lf):
    handler, exporter = lf
    usage = {
        "input_tokens": 10050,
        "output_tokens": 20,
        "total_tokens": 10070,
        "input_token_details": {"cache_read": 9000},
    }
    model = FakeChat(
        usage=usage,
        info={"headers": LITELLM_BREAKDOWN_HEADERS},
        out={"token_usage": {"cache_creation_input_tokens": 1000}},
    )
    await run_async(model, handler)
    cost = generation_attrs(exporter)["cost_details"]
    assert cost["input"] == pytest.approx(0.0066 - 0.0027 - 0.00375)
    assert cost["input_cache_read"] == pytest.approx(0.0027)
    assert cost["input_cache_creation"] == pytest.approx(0.00375)
    assert cost["total"] == pytest.approx(0.0069)
    assert sum(v for k, v in cost.items() if k != "total") == pytest.approx(cost["total"])
