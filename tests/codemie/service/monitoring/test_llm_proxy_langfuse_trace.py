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

"""Langfuse trace export of LLM proxy requests, run against the real Langfuse SDK.

SDK facts these tests rely on (langfuse 4.15.2):
- ``Langfuse.start_observation(name=..., as_type="span", input=..., metadata=...)`` creates a span;
  the v3 ``Langfuse.start_span`` no longer exists on the client.
- ``langfuse.propagate_attributes(user_id, session_id, tags, trace_name, ...)`` sets trace attributes
  on spans created inside its context (``langfuse.trace.name``, ``user.id``, ``session.id``,
  ``langfuse.trace.tags``).
- ``Langfuse(tracer_provider=..., span_exporter=...)`` accepts a custom provider and exporter.

Langfuse ships only with ``codemie-enterprise``; where it is not installed these tests are skipped.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from unittest.mock import MagicMock, create_autospec, patch

import pytest

langfuse = pytest.importorskip("langfuse")

from langfuse._client.resource_manager import LangfuseResourceManager  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import (  # noqa: E402
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402

from codemie.configs import config  # noqa: E402
from codemie.core.constants import CLIENT_TYPE, LLM_MODEL, REQUEST_ID, SESSION_ID, USER_AGENT  # noqa: E402
from codemie.service.monitoring.llm_proxy_monitoring_service import LLMProxyMonitoringService  # noqa: E402

ENTERPRISE = "codemie.enterprise.langfuse"
LOG_MESSAGE = "Error sending LangFuse trace"
SERVICE_MODULE = "codemie.service.monitoring.llm_proxy_monitoring_service"

ATTR_TRACE_NAME = "langfuse.trace.name"
ATTR_USER = "user.id"
ATTR_SESSION = "session.id"
ATTR_TAGS = "langfuse.trace.tags"


class _CountingExporter(SpanExporter):
    """Stands in for the SDK's own OTLP exporter so nothing can leave the process."""

    def __init__(self) -> None:
        self.export_calls = 0

    def export(self, spans):
        self.export_calls += 1
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass


@pytest.fixture
def real_langfuse(monkeypatch, request):
    """Yield (client, exporter): a real Langfuse client whose spans land in an in-memory exporter."""
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    sdk_exporter = _CountingExporter()

    client = langfuse.Langfuse(
        # The SDK caches clients by public key; a unique key keeps our provider in use.
        public_key=f"pk-test-{uuid.uuid4().hex}",
        secret_key="sk-test",
        base_url="http://127.0.0.1:1",
        tracer_provider=provider,
        span_exporter=sdk_exporter,
        flush_interval=3600,
    )

    def _teardown():
        try:
            assert sdk_exporter.export_calls == 0, "SDK exporter fired during the test"
        finally:
            LangfuseResourceManager.reset()

    request.addfinalizer(_teardown)

    monkeypatch.setattr(config, "LLM_PROXY_LANGFUSE_TRACES", True)
    monkeypatch.setattr(f"{ENTERPRISE}.get_langfuse_client_or_none", lambda: client)
    monkeypatch.setattr(f"{ENTERPRISE}.is_langfuse_enabled", lambda: True)
    # Stand-in for the closed-source LangFuseService.get_propagate_attributes_context
    monkeypatch.setattr(
        f"{ENTERPRISE}.get_langfuse_trace_context",
        lambda **kwargs: langfuse.propagate_attributes(**kwargs),
    )
    return client, exporter


@pytest.fixture
def proxy_logger():
    """Replace the service logger (it does not propagate, so caplog cannot see it)."""
    with patch(f"{SERVICE_MODULE}.logger") as mock_logger:
        yield mock_logger


def _warnings(logger_mock):
    return logger_mock.warning.call_args_list + logger_mock.error.call_args_list


def call_track(**overrides):
    """Call _track_observability_trace with realistic arguments; overrides replace any of them."""
    user = MagicMock()
    user.id = "user-42"
    user.username = "test_user"
    start = datetime(2026, 1, 1, 12, 0, 0)
    kwargs = {
        "user": user,
        "endpoint": "/v1/chat/completions",
        "request_info": {
            SESSION_ID: "session-1",
            LLM_MODEL: "gpt-4",
            CLIENT_TYPE: "codemie-cli",
            REQUEST_ID: "req-1",
            USER_AGENT: "ua/1.0",
        },
        "request_body": {"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]},
        "response_status": 200,
        "duration_ms": 250.0,
        "start_time": start,
        "end_time": start + timedelta(milliseconds=250),
        "error_message": None,
    }
    kwargs.update(overrides)
    return LLMProxyMonitoringService._track_observability_trace(**kwargs)


def test_exports_span_with_trace_attributes(real_langfuse):
    _, exporter = real_langfuse

    call_track()

    spans = exporter.get_finished_spans()
    assert [s.name for s in spans] == ["llm_proxy_chat_completions"]
    attrs = spans[0].attributes
    assert attrs[ATTR_TRACE_NAME] == "llm_proxy_chat_completions"
    assert attrs[ATTR_USER] == "test_user"
    assert attrs[ATTR_SESSION] == "session-1"
    assert set(attrs[ATTR_TAGS]) == {
        "llm_model:gpt-4",
        "endpoint:/v1/chat/completions",
        "client_type:codemie-cli",
        "status:200",
    }


def test_client_double_matches_sdk_api(monkeypatch, proxy_logger):
    """An autospecced client raises on any method the SDK lacks, so API drift fails here."""
    client = create_autospec(langfuse.Langfuse, instance=True)
    monkeypatch.setattr(config, "LLM_PROXY_LANGFUSE_TRACES", True)
    monkeypatch.setattr(f"{ENTERPRISE}.get_langfuse_client_or_none", lambda: client)
    monkeypatch.setattr(f"{ENTERPRISE}.is_langfuse_enabled", lambda: True)
    monkeypatch.setattr(
        f"{ENTERPRISE}.get_langfuse_trace_context",
        lambda **kwargs: langfuse.propagate_attributes(**kwargs),
    )

    call_track()

    client.start_observation.assert_called_once()
    assert client.start_observation.call_args.kwargs["as_type"] == "span"
    assert not _warnings(proxy_logger)


@pytest.mark.parametrize(
    ("endpoint", "expected_name"),
    [
        ("/v1/chat/completions", "llm_proxy_chat_completions"),
        ("/v1/messages", "llm_proxy_messages"),
        ("/v1/responses", "llm_proxy_responses"),
    ],
)
def test_each_endpoint_gets_own_trace(real_langfuse, proxy_logger, endpoint, expected_name):
    _, exporter = real_langfuse

    call_track(endpoint=endpoint)

    spans = exporter.get_finished_spans()
    assert [s.name for s in spans] == [expected_name]
    assert spans[0].attributes[ATTR_TRACE_NAME] == expected_name
    assert not _warnings(proxy_logger)


def test_span_content_matches_previous_shape(real_langfuse):
    _, exporter = real_langfuse
    body = {"model": "gpt-4", "messages": [{"role": "user", "content": "hi"}]}

    call_track(request_body=body)

    attrs = exporter.get_finished_spans()[0].attributes
    assert json.loads(attrs["langfuse.observation.input"]) == body
    assert json.loads(attrs["langfuse.observation.output"]) == {"status": 200, "duration_ms": 250}
    prefix = "langfuse.observation.metadata."
    metadata = {k[len(prefix) :]: v for k, v in attrs.items() if k.startswith(prefix)}
    assert metadata["llm_model"] == "gpt-4"
    assert metadata["endpoint"] == "/v1/chat/completions"
    assert metadata["client_type"] == "codemie-cli"
    assert metadata["request_id"] == "req-1"
    assert str(metadata["response_status"]) == "200"
    assert str(metadata["duration_ms"]) == "250"
    # session, user and tags travel through the trace context, not metadata keys
    assert "langfuse_session_id" not in metadata
    assert "langfuse_user_id" not in metadata
    assert "langfuse_tags" not in metadata


@pytest.mark.parametrize(
    ("status", "error_message", "level", "status_message"),
    [
        (500, "upstream exploded", "ERROR", "upstream exploded"),
        (500, None, "ERROR", "success"),
        (200, None, "DEFAULT", "success"),
    ],
)
def test_error_status_marks_span_error(real_langfuse, status, error_message, level, status_message):
    _, exporter = real_langfuse

    call_track(response_status=status, error_message=error_message)

    attrs = exporter.get_finished_spans()[0].attributes
    assert attrs["langfuse.observation.level"] == level
    assert attrs["langfuse.observation.status_message"] == status_message


def _disable_flag(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROXY_LANGFUSE_TRACES", False)


def _no_client(monkeypatch):
    monkeypatch.setattr(f"{ENTERPRISE}.get_langfuse_client_or_none", lambda: None)


def _langfuse_traces_off(monkeypatch):
    monkeypatch.setattr(f"{ENTERPRISE}.is_langfuse_enabled", lambda: False)


@pytest.mark.parametrize("disable", [_disable_flag, _no_client, _langfuse_traces_off])
def test_no_trace_when_disabled(real_langfuse, monkeypatch, proxy_logger, disable):
    _, exporter = real_langfuse
    disable(monkeypatch)

    call_track()

    assert exporter.get_finished_spans() == ()
    assert not _warnings(proxy_logger)


def test_no_trace_without_session_id(real_langfuse, proxy_logger):
    _, exporter = real_langfuse

    call_track(request_info={LLM_MODEL: "gpt-4", CLIENT_TYPE: "codemie-cli"})

    assert exporter.get_finished_spans() == ()
    assert not _warnings(proxy_logger)


def test_langfuse_failure_is_warning_only(monkeypatch, proxy_logger):
    client = create_autospec(langfuse.Langfuse, instance=True)
    client.start_observation.side_effect = RuntimeError("langfuse down")
    monkeypatch.setattr(config, "LLM_PROXY_LANGFUSE_TRACES", True)
    monkeypatch.setattr(f"{ENTERPRISE}.get_langfuse_client_or_none", lambda: client)
    monkeypatch.setattr(f"{ENTERPRISE}.is_langfuse_enabled", lambda: True)
    monkeypatch.setattr(
        f"{ENTERPRISE}.get_langfuse_trace_context",
        lambda **kwargs: langfuse.propagate_attributes(**kwargs),
    )

    result = call_track()

    assert result is None
    warnings = _warnings(proxy_logger)
    assert len(warnings) == 1
    assert LOG_MESSAGE in warnings[0].args[0]
