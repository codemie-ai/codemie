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

"""Every request and background job resolves models for its owner.

A patched get_llm_by_credentials records current_user_id() on each path: the request after authentication
(assistant and workflow generators, scheduled trigger runs, which call the API back as the owner), datasource
indexing (chunk summaries and docs generation), workflow runs and their parallel branches, and an agent run handed
to a plain thread pool (KB tools). A hedged chat reads the cohort once across its worker threads.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from time import time as now
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from codemie.service.cohort.cohort_access_reader import CohortLimit
from codemie.core import dependecies
from codemie.service.llm.model_access_context import cohort_list, current_scope, current_user_id, model_access_scope

OWNER = "owner-1"
CTX = "codemie.service.llm.model_access_context"


@pytest.fixture
def observed():
    """get_llm_by_credentials replaced by a recorder of who it would resolve the model for."""
    seen: list[str | None] = []

    def _record(*_args, **_kwargs):
        seen.append(current_user_id())
        return MagicMock()

    with patch.object(dependecies, "get_llm_by_credentials", side_effect=_record):
        yield seen


def _resolve_model(*_args, **_kwargs):
    return dependecies.get_llm_by_credentials(llm_model="gpt-4", request_id="req")


def _on_plain_thread(fn):
    """Run fn on a new thread that inherits no context, like the job and agent pools."""
    thread = threading.Thread(target=fn)
    thread.start()
    thread.join()


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _user(user_id: str = OWNER):
    from codemie.rest_api.security.user import User

    return User(id=user_id, username="owner", name="owner")


class TestRequestAuthentication:
    @pytest.mark.anyio
    async def test_authentication_sets_the_user_on_the_request_scope(self, observed):
        from codemie.rest_api.security.authentication import authenticate

        provider = MagicMock()
        provider.authenticate_and_load_user = AsyncMock(return_value=_user())
        with (
            model_access_scope(None),
            patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider", return_value=provider),
            patch("codemie.rest_api.security.authentication.IdpFactory"),
        ):
            await authenticate(MagicMock(), internal_user_id=None, bind_key=None)
            _resolve_model()

        assert observed == [OWNER]

    @pytest.mark.anyio
    async def test_authentication_leaves_the_user_in_the_request_scope(self):
        from codemie.rest_api.security.authentication import authenticate

        user = _user()
        provider = MagicMock()
        provider.authenticate_and_load_user = AsyncMock(return_value=user)
        with (
            model_access_scope(None),
            patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider", return_value=provider),
            patch("codemie.rest_api.security.authentication.IdpFactory"),
        ):
            await authenticate(MagicMock(), internal_user_id=None, bind_key=None)

            assert current_scope().user is user

    @pytest.mark.anyio
    async def test_scheduled_trigger_call_back_acts_for_the_owner(self, observed):
        """Trigger actors call the API back with a signed owner id; that request resolves models for the owner."""
        from codemie.configs import config
        from codemie.rest_api.security.authentication import authenticate, sign_internal_request
        from codemie.rest_api.security.idp.local import LocalIdp

        headers = sign_internal_request(OWNER)
        header_map = {key: headers[key] for key in ("X-Bind-Nonce", "X-Bind-Timestamp")}
        request = MagicMock()
        request.headers.get = lambda key, default="": header_map.get(key, default)
        with (
            model_access_scope(None),
            patch.object(config, "ENV", "local"),
            patch.object(LocalIdp, "authenticate", new_callable=AsyncMock, return_value=_user()),
        ):
            await authenticate(request, internal_user_id=OWNER, bind_key=headers["X-Bind-Key"])
            _resolve_model()

        assert observed == [OWNER]

    @pytest.mark.anyio
    async def test_generator_route_on_the_handler_thread_acts_for_the_caller(self, observed):
        """A sync route (assistant or workflow generator) runs in a copy of the authenticated request context."""
        from codemie.rest_api.routers.assistant.generation import generate_assistant
        from codemie.rest_api.security.authentication import authenticate

        provider = MagicMock()
        provider.authenticate_and_load_user = AsyncMock(return_value=_user())
        raw_request = MagicMock()
        raw_request.state.uuid = "req"
        with (
            model_access_scope(None),
            patch("codemie.rest_api.security.user_providers.persistent.PersistentUserProvider", return_value=provider),
            patch("codemie.rest_api.security.authentication.IdpFactory"),
            patch("codemie.rest_api.routers.assistant.generation.validate_model_selection"),
            patch("codemie.service.llm_service.utils.set_llm_context"),
            patch(
                "codemie.rest_api.routers.assistant.generation.AssistantGeneratorService.generate_assistant_details",
                side_effect=_resolve_model,
            ),
        ):
            user = await authenticate(raw_request, internal_user_id=None, bind_key=None)
            context = contextvars.copy_context()
            await asyncio.to_thread(context.run, generate_assistant, raw_request, MagicMock(), user)

        assert observed == [OWNER]


class TestDatasourceJob:
    def _processor(self):
        from codemie.datasource.base_datasource_processor import BaseDatasourceProcessor
        from codemie.rest_api.models.index import IndexInfo

        class _Processor(BaseDatasourceProcessor):
            @property
            def _index_name(self) -> str:
                return "idx"

            def _init_loader(self):
                return MagicMock()

            def _init_index(self):
                self.index = MagicMock(spec=IndexInfo)

        index = MagicMock(spec=IndexInfo)
        index.project_name = "p"
        user = MagicMock()
        user.id = OWNER
        user.username = "owner"
        with patch("codemie.datasource.base_datasource_processor.ElasticSearchClient"):
            processor = _Processor(datasource_name="ds", user=user, index=index)
        processor._pre_scheduled = True
        processor._create_or_update_scheduler = MagicMock()
        processor._setup_processing_context = MagicMock()
        processor._persist_load_stats = MagicMock(return_value=None)
        processor._validate_indexing_result = MagicMock()
        processor._notify_callbacks_on_complete = MagicMock()
        processor.client = MagicMock()
        return processor

    def test_chunk_summaries_and_docs_generation_act_for_the_owner(self, observed):
        processor = self._processor()
        processor._process = MagicMock(side_effect=lambda: _resolve_model() and 1)  # chunk summaries
        processor._on_process_end = MagicMock(side_effect=_resolve_model)  # docs generation (README per folder)

        _on_plain_thread(processor.process)

        assert observed == [OWNER, OWNER]

    def test_the_job_scope_holds_the_datasource_user(self):
        processor = self._processor()
        seen = []
        processor._process = MagicMock(side_effect=lambda: seen.append(current_scope().user) or 1)
        processor._on_process_end = MagicMock()

        processor.process()

        assert seen == [processor.user]

    def test_the_job_scope_ends_with_the_job(self, observed):
        processor = self._processor()
        processor._process = MagicMock(return_value=1)
        processor._on_process_end = MagicMock()

        processor.process()

        assert current_user_id() is None


class TestWorkflowJob:
    def _executor(self):
        from codemie.core.workflow_models import WorkflowConfig
        from codemie.workflows.workflow import WorkflowExecutor

        config = Mock(spec=WorkflowConfig)
        config.id = "wf"
        config.name = "wf"
        config.project = "p"
        config.states = []
        config.assistants = []
        config.tools = []
        config.enable_summarization_node = False
        config.is_global = False
        user = Mock()
        user.id = OWNER
        user.username = "owner"
        with patch("codemie.workflows.workflow.WorkflowExecutionService"):
            return WorkflowExecutor(
                workflow_config=config, user_input="x", user=user, thought_queue=Mock(), execution_id="exec-1"
            )

    def test_nodes_and_parallel_branches_act_for_the_owner(self, observed):
        def run_graph(*_args, **_kwargs):
            _resolve_model()  # a node on the run thread
            # LangGraph runs parallel branches on threads that copy the run thread's context.
            branch = threading.Thread(target=contextvars.copy_context().run, args=(_resolve_model,))
            branch.start()
            branch.join()

        self._run(run_graph)

        assert observed == [OWNER, OWNER]

    def test_the_run_scope_holds_the_executing_user(self):
        seen = []

        executor = self._run(lambda *_args, **_kwargs: seen.append(current_scope().user))

        assert seen == [executor.user]

    def _run(self, run_graph):
        from codemie.workflows.workflow import WorkflowExecutor

        with (
            patch("codemie.workflows.workflow.get_observability_provider"),
            patch.object(WorkflowExecutor, "_auto_delete_execution"),
            patch.object(WorkflowExecutor, "_build_graph_config"),
            patch.object(WorkflowExecutor, "_start_thought_consumer_if_enabled"),
            patch.object(WorkflowExecutor, "_run_workflow_execution", side_effect=run_graph),
            patch("codemie.service.llm_service.utils.set_llm_context"),
        ):
            executor = self._executor()
            _on_plain_thread(executor._execute_workflow_stream)

        return executor


class TestAgentRunOnPlainPool:
    def test_kb_tool_in_an_agent_run_acts_for_the_requester(self, observed):
        """The agent is built in the request and run on assistant_executor, which copies no context."""
        from codemie.agents.agent_runtime_utils import capture_run_context, with_captured_origin

        class _Agent:
            def __init__(self):
                capture_run_context(self)

            @with_captured_origin
            def stream(self):
                _resolve_model()  # e.g. search_kb building its own LLM

        with model_access_scope(OWNER):
            agent = _Agent()
        _on_plain_thread(agent.stream)

        assert observed == [OWNER]


class TestHedgedChat:
    @staticmethod
    def _run(read, fast_path_tool, agent):
        """Run one hedged chat turn whose cohort is read by `read`; return its chunks and the patched reader."""
        from codemie.core.models import AssistantChatRequest
        from codemie.core.thread import ThreadedGenerator
        from codemie.rest_api.handlers.hedged_handler import HedgedAssistantHandler
        from codemie.rest_api.models.hedging import HedgingConfig, HedgingToolDetails

        assistant = Mock()
        assistant.id = "a"
        assistant.name = "a"
        assistant.llm_model_type = "gpt-4"
        assistant.hedging_config = HedgingConfig(tool=HedgingToolDetails(name="t"), timeout_ms=200)
        user = Mock()
        user.id = OWNER
        user.username = "owner"
        user.email = "o@x"
        handler = HedgedAssistantHandler(assistant, user, "req")
        raw_request = Mock()
        raw_request.state.uuid = "req"
        queue = ThreadedGenerator(request_uuid="req", user_id=OWNER, conversation_id="")

        def agent_stream(**_kwargs):
            agent()
            queue.queue.put('{"generated": "ok", "generated_chunk": null, "last": false, "thought": null}')
            queue.queue.put(StopIteration)

        async def _drain(body):
            return [chunk async for chunk in body]

        with (
            patch(f"{CTX}.customer_config", is_feature_enabled=MagicMock(return_value=True)),
            patch(f"{CTX}.cohort_list_for_user", side_effect=read) as reader,
            patch(
                "codemie.rest_api.handlers.hedged_handler.HedgingToolService.instantiate", side_effect=fast_path_tool
            ),
            patch(
                "codemie.rest_api.handlers.assistant_handlers.AssistantService.build_agent",
                return_value=Mock(stream=agent_stream),
            ),
            patch("codemie.rest_api.handlers.hedged_handler.ThreadedGenerator", return_value=queue),
            patch("codemie.rest_api.handlers.hedged_handler.extract_custom_headers", return_value={}),
            patch("codemie.rest_api.handlers.hedged_handler.set_disable_prompt_cache"),
            patch.object(handler, "save_chat_history"),
            patch("codemie.rest_api.handlers.hedged_handler.logger"),
            model_access_scope(OWNER),
        ):
            response = handler._handle_stream(AssistantChatRequest(text="q", save_history=False), raw_request, now())
            return asyncio.run(_drain(response.body_iterator)), reader

    @staticmethod
    def _no_fast_path(*_args, **_kwargs):
        raise ValueError("no fast path")

    def test_a_hedged_chat_reads_the_cohort_once(self):
        def slow_read(_user_id):
            time.sleep(0.1)
            return CohortLimit(frozenset({"gpt-4"}))

        def fast_path_tool(*_args, **_kwargs):
            cohort_list("fast_path")
            self._no_fast_path()

        _chunks, reader = self._run(slow_read, fast_path_tool, lambda: cohort_list("agent"))

        reader.assert_called_once_with(OWNER)

    def test_a_hedged_chat_still_runs_when_the_cohort_cannot_be_read(self):
        chunks, _reader = self._run(RuntimeError("db down"), self._no_fast_path, lambda: None)

        assert any('"generated": "ok"' in str(chunk) for chunk in chunks)
