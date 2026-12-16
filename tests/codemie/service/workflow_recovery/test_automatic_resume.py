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

"""Request-free prepare/start callbacks for the automatic resume."""

import contextvars
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from codemie.core.workflow_models.workflow_config import WorkflowMode
from codemie.service.workflow_recovery import automatic_resume as module
from codemie.workflows.execution_registry import ExecutionRegistry

EXEC_ID = "exec-1"
OWNERSHIP = MagicMock(name="ownership")


@pytest.fixture
def env():
    execution = SimpleNamespace(
        execution_id=EXEC_ID,
        workflow_id="wf-1",
        created_by=SimpleNamespace(user_id="u-1"),
        checkpoints=[SimpleNamespace(timestamp="t1")],
        prompt="the prompt",
        file_names=["file-ref"],
    )
    config = SimpleNamespace(id="wf-1", mode=WorkflowMode.SEQUENTIAL, project="proj")
    user = MagicMock(id="u-1")
    ability = MagicMock()
    ability.can.return_value = True
    with (
        patch.object(module.WorkflowService, "find_workflow_execution_by_id", return_value=execution),
        patch.object(module.WorkflowService, "get_workflow", return_value=config),
        patch("codemie.triggers.bindings.utils.resolve_trigger_user", return_value=user) as resolve,
        patch.object(module, "Ability", return_value=ability),
        patch.object(module.request_summary_manager_module, "create_request_summary") as summary,
        patch.object(module, "set_disable_prompt_cache") as cache,
        patch.object(module.WorkflowExecutor, "create_executor") as create,
    ):
        yield SimpleNamespace(
            execution=execution, config=config, user=user, ability=ability, resolve=resolve,
            summary=summary, cache=cache, create=create,
        )  # fmt: skip


def _prepare():
    prepare, _ = module.build_callbacks(EXEC_ID)
    return prepare(OWNERSHIP)


def test_prepare_refuses_owner_without_read_access(env):
    env.ability.can.return_value = False
    with pytest.raises(PermissionError):
        _prepare()
    env.create.assert_not_called()


def test_prepare_refuses_autonomous_workflow(env):
    env.config.mode = WorkflowMode.AUTONOMOUS
    with pytest.raises(ValueError):
        _prepare()
    env.create.assert_not_called()


def test_prepare_refuses_inactive_owner(env):
    env.resolve.return_value = None
    with pytest.raises(ValueError):
        _prepare()
    env.create.assert_not_called()


def test_prepare_refuses_missing_created_by(env):
    env.execution.created_by = None
    with pytest.raises(ValueError):
        _prepare()
    env.create.assert_not_called()


def test_prepare_builds_executor_that_resumes_from_checkpoint(env):
    result = _prepare()

    env.create.assert_called_once()
    kwargs = env.create.call_args.kwargs
    assert kwargs["resume_execution"] is True
    assert kwargs["automatic_resume"] is True
    assert kwargs["user_input"] is None
    assert kwargs["execution_id"] == EXEC_ID
    assert kwargs["user"] is env.user
    assert kwargs["workflow_config"] is env.config
    assert "request_headers" not in kwargs
    # The checkpoint restores graph state, not the executor's files: the original uploads are passed again.
    assert kwargs["file_names"] == ["file-ref"]
    assert result is env.create.return_value
    env.summary.assert_called_once()
    env.cache.assert_called_once_with(True)


def test_prepare_starts_from_persisted_input_when_no_checkpoint_exists(env):
    """The pod died before the first checkpoint: the saved prompt and files start the graph under the same id."""
    env.execution.checkpoints = []

    result = _prepare()

    kwargs = env.create.call_args.kwargs
    assert not kwargs.get("resume_execution")
    assert kwargs["user_input"] == "the prompt"
    assert kwargs["file_names"] == ["file-ref"]
    assert kwargs["execution_id"] == EXEC_ID
    assert kwargs["automatic_resume"] is True
    assert kwargs["held_ownership"] is OWNERSHIP
    assert result is env.create.return_value


def test_start_frees_pending_slot_when_stream_raises():
    registry = ExecutionRegistry()
    assert registry.reserve_slot(EXEC_ID, 5)
    executor = MagicMock()
    executor.stream.side_effect = RuntimeError("boom")
    _, start = module.build_callbacks(EXEC_ID)

    with patch.object(module, "execution_registry", registry), patch.object(module.threading, "Thread") as thread_cls:
        # Run the thread target inline to keep the test deterministic.
        thread_cls.side_effect = lambda target, args=(), **kw: SimpleNamespace(
            start=lambda: target(*args), daemon=kw.get("daemon")
        )
        start(executor)

    assert registry.count() == 0
    assert thread_cls.call_args.kwargs.get("daemon") is True


def test_run_thread_sees_the_prompt_cache_flag_set_before_start():
    from codemie.core.dependecies import get_disable_prompt_cache, set_disable_prompt_cache

    seen = {}
    executor = MagicMock()
    executor.stream.side_effect = lambda: seen.setdefault("disable_cache", get_disable_prompt_cache())
    _, start = module.build_callbacks(EXEC_ID)

    def run_in_fresh_context():
        set_disable_prompt_cache(True)
        start(executor)

    contextvars.Context().run(run_in_fresh_context)
    for thread in [t for t in threading.enumerate() if t.name == f"auto-resume-{EXEC_ID}"]:
        thread.join(timeout=5)

    assert seen == {"disable_cache": True}
