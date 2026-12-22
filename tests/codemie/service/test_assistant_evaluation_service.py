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

import contextlib
import uuid as _uuid
from unittest.mock import MagicMock, create_autospec, patch

import pytest

from codemie.service.assistant_evaluation_service import AssistantEvaluationService

SERVICE = "codemie.service.assistant_evaluation_service"


def _response(generated="response text", success=True, agent_error=None):
    return MagicMock(generated=generated, success=success, agent_error=agent_error)


class _FakeExperimentResult:
    def format(self, include_item_results=False):
        return "fake experiment result"


def _run_items(items, task, outcomes):
    for item in items:
        try:
            outcomes.append(task(item=item))
        except Exception as e:  # the SDK records the failure and continues with the next item
            outcomes.append(e)
    return _FakeExperimentResult()


class _FakeDataset:
    """Stands in for the Langfuse dataset: runs the task per item and continues after an item fails."""

    def __init__(self, items, outcomes):
        self.items = items
        self.outcomes = outcomes

    def run_experiment(self, *, name, task, max_concurrency=1, **kwargs):
        return _run_items(self.items, task, self.outcomes)


class _FakeClient:
    def __init__(self, dataset):
        self._dataset = dataset

    def get_dataset(self, name):
        return self._dataset


def _run(handler, items, system_prompt=None, assistant=None, client=None, outcomes=None):
    """Run _run_evaluation_task; a fake client and dataset collect per-item outcomes (no Langfuse SDK needed)."""
    outcomes = [] if outcomes is None else outcomes
    client = client or _FakeClient(_FakeDataset(items, outcomes))
    propagate = MagicMock(return_value=contextlib.nullcontext())

    with (
        patch(f"{SERVICE}.get_request_handler", return_value=handler),
        patch(f"{SERVICE}.require_langfuse_client", return_value=client),
        patch(f"{SERVICE}.get_langfuse_propagate_context", propagate),
    ):
        AssistantEvaluationService._run_evaluation_task(
            assistant=assistant or MagicMock(),
            dataset_id="ds-1",
            experiment_name="exp-1",
            system_prompt=system_prompt,
        )

    return propagate, outcomes


def _item(text="test query"):
    item = MagicMock()
    item.input = text
    return item


def _make_context(system_prompt):
    handler = MagicMock()
    handler.process_request.return_value = _response()
    _run(handler, [_item()], system_prompt=system_prompt)
    return handler


class TestRunEvaluationTask:
    def test_without_system_prompt_does_not_raise(self):
        """Omitting system_prompt must not raise a ValidationError."""
        mock_handler = _make_context(system_prompt=None)
        chat_request = mock_handler.process_request.call_args[0][0]
        assert chat_request.system_prompt == ""

    def test_with_system_prompt_forwards_value(self):
        """Providing system_prompt must forward it to AssistantChatRequest."""
        mock_handler = _make_context(system_prompt="custom override")
        chat_request = mock_handler.process_request.call_args[0][0]
        assert chat_request.system_prompt == "custom override"

    def test_conversation_id_is_unique_uuid_per_item(self):
        """Each item gets its own UUID as conversation_id so its trace links to a unique session."""
        mock_handler = _make_context(system_prompt=None)
        chat_request = mock_handler.process_request.call_args[0][0]
        _uuid.UUID(chat_request.conversation_id)  # raises if not a valid UUID
        assert chat_request.conversation_id != "exp-1"

    def test_propagate_receives_same_id_as_conversation_id_and_assistant_metadata(self):
        """The helper gets the conversation_id and assistant id."""
        handler = MagicMock()
        handler.process_request.return_value = _response()
        assistant = MagicMock(id="asst-1")

        propagate, outcomes = _run(handler, [_item()], assistant=assistant)

        chat_request = handler.process_request.call_args[0][0]
        propagate.assert_called_once_with(session_id=chat_request.conversation_id, metadata={"assistant_id": "asst-1"})
        _uuid.UUID(propagate.call_args.kwargs["session_id"])
        assert outcomes == ["response text"]

    def test_failed_generation_fails_item_and_run_continues(self):
        """AC8: a failed handler result raises (not returned as output) and later items still run."""
        handler = MagicMock()
        handler.process_request.side_effect = [
            _response(generated="LLM exploded", success=False, agent_error="boom details"),
            _response(generated="ok"),
        ]

        _, outcomes = _run(handler, [_item("q1"), _item("q2")])

        assert isinstance(outcomes[0], Exception)
        assert "boom details" in str(outcomes[0])
        assert outcomes[1] == "ok"
        assert handler.process_request.call_count == 2

    def test_handler_exception_fails_item_and_run_continues(self):
        handler = MagicMock()
        handler.process_request.side_effect = [RuntimeError("handler down"), _response(generated="ok")]

        _, outcomes = _run(handler, [_item("q1"), _item("q2")])

        assert isinstance(outcomes[0], RuntimeError)
        assert outcomes[1] == "ok"


class TestAgainstRealSdk:
    """Checks that need the real Langfuse SDK; they skip only when it is not installed."""

    @pytest.fixture
    def sdk_client(self):
        langfuse = pytest.importorskip("langfuse")
        from langfuse._client.datasets import DatasetClient

        outcomes = []
        items = [_item()]
        dataset = create_autospec(DatasetClient, instance=True)
        dataset.items = items
        dataset.run_experiment.side_effect = lambda *, name, task, **kwargs: _run_items(items, task, outcomes)
        client = create_autospec(langfuse.Langfuse, instance=True)
        client.get_dataset.return_value = dataset
        return client, dataset, items, outcomes

    def test_run_uses_helper_not_client_propagate_attributes(self, sdk_client):
        """Autospec has no client.propagate_attributes (it would raise AttributeError); calls match the SDK."""
        client, dataset, items, outcomes = sdk_client
        handler = MagicMock()
        handler.process_request.return_value = _response()

        propagate, _ = _run(handler, items, assistant=MagicMock(id="asst-1"), client=client, outcomes=outcomes)

        assert outcomes == ["response text"]
        client.get_dataset.assert_called_once_with("ds-1")
        dataset.run_experiment.assert_called_once()
        chat_request = handler.process_request.call_args[0][0]
        propagate.assert_called_once_with(session_id=chat_request.conversation_id, metadata={"assistant_id": "asst-1"})
        _uuid.UUID(propagate.call_args.kwargs["session_id"])
