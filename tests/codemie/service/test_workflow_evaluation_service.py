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

from codemie.core.exceptions import ExtendedHTTPException
from codemie.core.models import EvaluationResponse
from codemie.core.workflow_models import WorkflowExecutionStatusEnum
from codemie.service.workflow_evaluation_service import WorkflowEvaluationService

SERVICE_MODULE = "codemie.service.workflow_evaluation_service"


class TestEvaluateWorkflow:
    def test_returns_evaluation_response_with_experiment_name(self):
        mock_langfuse = MagicMock()
        mock_langfuse.get_dataset.return_value = MagicMock(items=[])
        background_tasks = MagicMock()

        with patch(
            f"{SERVICE_MODULE}.require_langfuse_client",
            return_value=mock_langfuse,
        ):
            response = WorkflowEvaluationService.evaluate_workflow(
                workflow_config=MagicMock(),
                dataset_id="ds-1",
                experiment_name="exp-1",
                max_concurrency=1,
                background_tasks=background_tasks,
                user=MagicMock(),
                raw_request=MagicMock(),
            )

        assert isinstance(response, EvaluationResponse)
        assert response.experiment_name == "exp-1"

    def test_raises_503_when_langfuse_unavailable(self):
        background_tasks = MagicMock()

        with patch(
            f"{SERVICE_MODULE}.require_langfuse_client",
            side_effect=ExtendedHTTPException(code=503, message="LangFuse not available"),
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                WorkflowEvaluationService.evaluate_workflow(
                    workflow_config=MagicMock(),
                    dataset_id="ds-1",
                    experiment_name="exp-1",
                    max_concurrency=1,
                    background_tasks=background_tasks,
                    user=MagicMock(),
                    raw_request=MagicMock(),
                )

        assert exc_info.value.code == 503
        background_tasks.add_task.assert_not_called()

    def test_raises_400_when_dataset_not_found(self):
        mock_langfuse = MagicMock()
        mock_langfuse.get_dataset.side_effect = Exception("no such dataset")
        background_tasks = MagicMock()

        with patch(
            f"{SERVICE_MODULE}.require_langfuse_client",
            return_value=mock_langfuse,
        ):
            with pytest.raises(ExtendedHTTPException) as exc_info:
                WorkflowEvaluationService.evaluate_workflow(
                    workflow_config=MagicMock(),
                    dataset_id="missing",
                    experiment_name="exp-1",
                    max_concurrency=1,
                    background_tasks=background_tasks,
                    user=MagicMock(),
                    raw_request=MagicMock(),
                )

        assert exc_info.value.code == 400
        background_tasks.add_task.assert_not_called()

    def test_schedules_background_task_with_arguments(self):
        mock_langfuse = MagicMock()
        mock_langfuse.get_dataset.return_value = MagicMock(items=[])
        background_tasks = MagicMock()
        workflow_config = MagicMock()
        user = MagicMock()
        raw_request = MagicMock()

        with patch(
            f"{SERVICE_MODULE}.require_langfuse_client",
            return_value=mock_langfuse,
        ):
            WorkflowEvaluationService.evaluate_workflow(
                workflow_config=workflow_config,
                dataset_id="ds-1",
                experiment_name="exp-1",
                max_concurrency=3,
                background_tasks=background_tasks,
                user=user,
                raw_request=raw_request,
            )

        background_tasks.add_task.assert_called_once()
        _, kwargs = background_tasks.add_task.call_args
        assert kwargs["dataset_id"] == "ds-1"
        assert kwargs["experiment_name"] == "exp-1"
        assert kwargs["max_concurrency"] == 3
        assert kwargs["workflow_config"] is workflow_config
        assert kwargs["user"] is user


def _completed(output="workflow output", status=WorkflowExecutionStatusEnum.SUCCEEDED):
    return MagicMock(output=output, overall_status=status)


class _FakeExperimentResult:
    def format(self, include_item_results=False):
        return "fake experiment result"


def _run_items(items, task, results):
    # Mirror the real SDK: a per-item exception marks the item failed and the experiment continues.
    for item in items:
        try:
            results.append(task(item=item))
        except Exception as e:
            results.append(e)
    return _FakeExperimentResult()


class _FakeDataset:
    """Stands in for the Langfuse dataset: runs the task per item and continues after an item fails."""

    def __init__(self, items, captured):
        self.items = items
        self.captured = captured
        self.run_experiment_calls = 0

    def run_experiment(self, *, name, task, max_concurrency=1, **kwargs):
        self.run_experiment_calls += 1
        self.captured["name"] = name
        self.captured["max_concurrency"] = max_concurrency
        return _run_items(self.items, task, self.captured["results"])


class _FakeClient:
    def __init__(self, dataset):
        self._dataset = dataset

    def get_dataset(self, name):
        return self._dataset


class TestRunEvaluationTask:
    def _run(
        self,
        completed=None,
        stream_side_effect=None,
        state_output=None,
        items=None,
        workflow_config=None,
        client_factory=None,
    ):
        """Invoke _run_evaluation_task; return (dataset, captured, executor, propagate).

        A fake client and dataset are used by default (no Langfuse SDK needed). client_factory(items, captured)
        may return a (client, dataset) pair to run against SDK autospecs instead.
        """
        items = items or [MagicMock(input="test input")]
        captured = {"results": []}
        if client_factory is not None:
            client, dataset = client_factory(items, captured)
        else:
            dataset = _FakeDataset(items, captured)
            client = _FakeClient(dataset)

        execution = MagicMock()
        execution.execution_id = "exec-1"

        mock_executor = MagicMock()
        if stream_side_effect is not None:
            mock_executor.stream.side_effect = stream_side_effect
        propagate = MagicMock(return_value=contextlib.nullcontext())

        with (
            patch(f"{SERVICE_MODULE}.require_langfuse_client", return_value=client),
            patch(f"{SERVICE_MODULE}.get_langfuse_propagate_context", propagate),
            patch(f"{SERVICE_MODULE}.WorkflowService.create_workflow_execution", return_value=execution),
            patch(
                f"{SERVICE_MODULE}.WorkflowService.find_workflow_execution_by_id",
                return_value=completed or _completed(),
            ),
            patch(f"{SERVICE_MODULE}.WorkflowExecutor.create_executor", return_value=mock_executor) as create,
            patch(f"{SERVICE_MODULE}.get_last_completed_state_output", return_value=state_output),
        ):
            WorkflowEvaluationService._run_evaluation_task(
                workflow_config=workflow_config or MagicMock(),
                dataset_id="ds-1",
                experiment_name="exp-1",
                max_concurrency=2,
                user=MagicMock(),
                raw_request=MagicMock(),
            )

        captured["create_executor"] = create
        return dataset, captured, mock_executor, propagate

    def test_calls_run_experiment_with_name_and_concurrency(self):
        dataset, captured, _, _ = self._run()
        assert dataset.run_experiment_calls == 1
        assert captured["name"] == "exp-1"
        assert captured["max_concurrency"] == 2

    def test_item_task_returns_execution_output_on_success(self):
        _, captured, mock_executor, _ = self._run(completed=_completed(output="the answer"))
        assert captured["results"] == ["the answer"]
        mock_executor.stream.assert_called_once()

    def test_item_task_reraises_exception_on_error(self):
        _, captured, _, _ = self._run(stream_side_effect=RuntimeError("boom"))
        assert isinstance(captured["results"][0], RuntimeError)

    def test_item_task_passes_unique_uuid_as_session_id_and_workflow_metadata(self):
        """The helper and create_executor share a per-item UUID; the client has no propagate_attributes."""
        workflow_config = MagicMock(id="wf-1")
        _, captured, _, propagate = self._run(workflow_config=workflow_config)

        session_id = captured["create_executor"].call_args.kwargs["session_id"]
        _uuid.UUID(session_id)
        propagate.assert_called_once_with(session_id=session_id, metadata={"workflow_id": "wf-1"})

    def test_failed_execution_fails_item_with_recorded_error_and_run_continues(self):
        """AC8: a FAILED execution raises with the recorded error text; later items still run."""
        failed = _completed(output="node X crashed", status=WorkflowExecutionStatusEnum.FAILED)
        _, captured, _, _ = self._run(completed=failed, items=[MagicMock(input="a"), MagicMock(input="b")])

        assert len(captured["results"]) == 2
        assert all(isinstance(r, Exception) and "node X crashed" in str(r) for r in captured["results"])

    def test_empty_output_on_success_falls_back_to_last_completed_state_output(self):
        _, captured, _, _ = self._run(completed=_completed(output=None), state_output="state answer")
        assert captured["results"] == ["state answer"]

    @pytest.mark.parametrize("state_output", [None, ""])
    def test_succeeded_execution_without_any_output_fails_item(self, state_output):
        """CR-002: no recorded output and no state output must fail the item, not complete it empty."""
        _, captured, _, _ = self._run(completed=_completed(output=None), state_output=state_output)

        assert len(captured["results"]) == 1
        error = captured["results"][0]
        assert isinstance(error, RuntimeError)
        assert "produced no output" in str(error)
        assert "exec-1" in str(error)

    @pytest.mark.parametrize(
        "status",
        [
            WorkflowExecutionStatusEnum.ABORTED,
            WorkflowExecutionStatusEnum.INTERRUPTED,
            WorkflowExecutionStatusEnum.AUTHENTICATION_REQUIRED,
        ],
    )
    def test_non_succeeded_status_fails_item(self, status):
        """AC8: any status other than SUCCEEDED fails the item and names the status and output."""
        _, captured, _, _ = self._run(completed=_completed(output="auth needed", status=status), state_output="x")

        assert len(captured["results"]) == 1
        error = captured["results"][0]
        assert isinstance(error, RuntimeError)
        assert status.value in str(error)
        assert "auth needed" in str(error)


class TestAgainstRealSdk:
    """Checks that need the real Langfuse SDK; they skip only when it is not installed."""

    @pytest.fixture
    def sdk_client_factory(self):
        langfuse = pytest.importorskip("langfuse")
        from langfuse._client.datasets import DatasetClient

        def factory(items, captured):
            dataset = create_autospec(DatasetClient, instance=True)
            dataset.items = items

            def fake_run_experiment(*, name, task, max_concurrency, **kwargs):
                captured["name"] = name
                captured["max_concurrency"] = max_concurrency
                return _run_items(items, task, captured["results"])

            dataset.run_experiment.side_effect = fake_run_experiment
            client = create_autospec(langfuse.Langfuse, instance=True)
            client.get_dataset.return_value = dataset
            return client, dataset

        return factory

    def test_run_uses_helper_not_client_propagate_attributes(self, sdk_client_factory):
        """Autospec has no client.propagate_attributes (it would raise AttributeError); calls match the SDK."""
        dataset, captured, _, propagate = TestRunEvaluationTask()._run(
            workflow_config=MagicMock(id="wf-1"),
            completed=_completed(output="the answer"),
            client_factory=sdk_client_factory,
        )

        assert captured["results"] == ["the answer"]
        dataset.run_experiment.assert_called_once()
        session_id = captured["create_executor"].call_args.kwargs["session_id"]
        _uuid.UUID(session_id)
        propagate.assert_called_once_with(session_id=session_id, metadata={"workflow_id": "wf-1"})
