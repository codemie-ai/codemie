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

"""A pooled session closed between acquisition and run is replaced once; unrecoverable cases say what to check."""

import threading
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from langchain_core.tools import ToolException
from llm_sandbox.exceptions import NotOpenSessionError

from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
from codemie_tools.data_management.code_executor.models import ExecutionMode, SandboxMode
from codemie_tools.data_management.code_executor.run_observer import RunOutcome, SandboxFailure

MOD = "codemie_tools.data_management.code_executor.code_executor_tool"


def _session(open_: bool = True) -> MagicMock:
    session = MagicMock(name="session")
    session.is_open = open_
    session._codemie_pod_name = "pod-1"
    session.is_safe.return_value = (True, [])
    session.run.return_value = MagicMock(exit_code=0, stdout="ok", stderr="")
    return session


def _tool(input_files=None) -> CodeExecutorTool:
    tool = CodeExecutorTool(
        file_repository=MagicMock(), execution_mode=ExecutionMode.SANDBOX, input_files=input_files or []
    )
    tool.config = tool.config.model_copy(update={"sandbox_mode": SandboxMode.SHARED, "creator_env": "codemie"})
    return tool


def _run(tool, acquisitions, export_files=None, lock=None, on_upload=None, on_export=None):
    """Run the tool with each acquisition yielding the next session (an exception instance is raised instead)."""
    queue = list(acquisitions)
    calls = []

    @contextmanager
    def fake_sandbox_session(workdir, sandbox_run=None):
        calls.append(sandbox_run)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        yield item

    lock = lock or threading.RLock()
    with (
        patch.object(tool, "_sandbox_session", side_effect=fake_sandbox_session),
        patch.object(tool, "_get_user_workdir", return_value="/home/codemie/u"),
        patch.object(tool, "_validate_export_paths"),
        patch.object(tool, "_upload_files_to_sandbox", side_effect=on_upload) as upload,
        patch.object(
            tool,
            "_export_files_from_execution",
            side_effect=on_export,
            return_value=["out.txt"] if export_files else [],
        ) as export,
        patch.object(tool, "_format_execution_result", return_value="done"),
        patch(f"{MOD}.SandboxSessionManager") as manager_cls,
    ):
        manager_cls.return_value._get_or_create_lock.return_value = lock
        try:
            result = tool.execute("print(1)", export_files=export_files)
        except Exception as error:
            result = error
    return result, manager_cls.return_value.evict, upload, export, calls


def test_closed_first_session_is_evicted_and_replaced():
    first, second = _session(open_=False), _session()

    result, evict, _, _, _ = _run(_tool(), [first, second])

    assert "done" in result
    evict.assert_called_once_with(first)
    first.run.assert_not_called()
    second.run.assert_called_once()


def test_retry_carries_input_files_and_exports():
    first, second = _session(open_=False), _session()
    tool = _tool(input_files=[MagicMock()])

    result, _, upload, export, _ = _run(tool, [first, second], export_files=["out.txt"])

    assert result.endswith("out.txt")
    assert [c.args[0] for c in upload.call_args_list] == [second]
    assert [c.args[0] for c in export.call_args_list] == [second]


def test_both_sessions_closed_gives_admin_message_without_running():
    first, second = _session(open_=False), _session(open_=False)

    result, _, _, _, _ = _run(_tool(), [first, second])

    assert isinstance(result, ToolException)
    assert "administrator should check the code executor pods" in str(result)
    assert "NotOpenSessionError" not in str(result)
    first.run.assert_not_called()
    second.run.assert_not_called()


def test_closed_between_check_and_run_is_retried_before_submission():
    first, second = _session(), _session()
    first_open = iter([True, False])  # open at acquisition, closed when the pod lock is held
    type(first).is_open = property(lambda self: next(first_open))

    result, evict, _, _, _ = _run(_tool(), [first, second])

    assert "done" in result
    first.run.assert_not_called()
    second.run.assert_called_once()


def test_session_closing_during_upload_is_retried():
    first, second = _session(), _session()
    tool = _tool(input_files=[MagicMock()])

    result, evict, upload, _, _ = _run(tool, [first, second], on_upload=[NotOpenSessionError(), None])

    assert "done" in result
    evict.assert_called_once_with(first)
    first.run.assert_not_called()
    second.run.assert_called_once()


def test_session_closing_during_validation_is_retried():
    first, second = _session(), _session()
    first.is_safe.side_effect = NotOpenSessionError

    result, evict, _, _, _ = _run(_tool(), [first, second])

    assert "done" in result
    evict.assert_called_once_with(first)
    first.run.assert_not_called()
    second.run.assert_called_once()


def test_not_open_error_from_run_is_not_retried():
    session = _session()
    session.run.side_effect = NotOpenSessionError

    result, evict, _, _, calls = _run(_tool(), [session, _session()])

    assert isinstance(result, ToolException)
    assert "administrator should check" in str(result)
    assert "NotOpenSessionError" not in str(result)
    session.run.assert_called_once()
    evict.assert_not_called()
    assert len(calls) == 1


def test_failed_replacement_acquire_gives_admin_message_and_keeps_outcome():
    failure = SandboxFailure("pods not ready", RunOutcome.CAPACITY_REJECTED)

    result, _, _, _, _ = _run(_tool(), [_session(open_=False), failure])

    assert isinstance(result, SandboxFailure)
    assert result.outcome is RunOutcome.CAPACITY_REJECTED
    assert "administrator should check" in str(result)
    assert "pods not ready" not in str(result)


def test_failed_replacement_acquire_tool_exception_gives_admin_message():
    result, _, _, _, _ = _run(_tool(), [_session(open_=False), ToolException("pod-9 gone")])

    assert isinstance(result, ToolException)
    assert "administrator should check" in str(result)
    assert "pod-9" not in str(result)


def test_first_acquire_failure_is_not_retried():
    result, evict, _, _, calls = _run(_tool(), [ToolException("boom"), _session()])

    assert str(result) == "boom"
    assert len(calls) == 1
    evict.assert_not_called()


def test_at_most_one_retry_and_observer_only_on_first_acquire():
    sessions = [_session(open_=False) for _ in range(3)]

    result, evict, _, _, calls = _run(_tool(), sessions)

    assert isinstance(result, ToolException)
    assert len(calls) == 2
    assert calls[0] is not None and calls[1] is None
    evict.assert_called_once()


def test_retried_run_reports_its_exit_code_to_observer():
    second = _session()
    second.run.return_value = MagicMock(exit_code=3, stdout="", stderr="")

    _, _, _, _, calls = _run(_tool(), [_session(open_=False), second])

    assert calls[0].outcome is RunOutcome.SCRIPT_ERROR


def test_pod_lock_wait_is_bounded_and_the_lock_is_never_left_held():
    lock = threading.Lock()
    release_holder = threading.Event()
    holding = threading.Event()

    def hold_the_pod():
        with lock:
            holding.set()
            release_holder.wait(10)

    holder = threading.Thread(target=hold_the_pod)
    holder.start()
    holding.wait(5)
    tool = _tool()
    tool.config = tool.config.model_copy(update={"execution_timeout": 0.1})
    session = _session()

    try:
        with patch(f"{MOD}._POD_LOCK_WAIT_MARGIN_SECONDS", 0.1):
            started = time.monotonic()
            result, _, _, _, _ = _run(tool, [session], lock=lock)
            waited = time.monotonic() - started
    finally:
        release_holder.set()
        holder.join(5)

    assert isinstance(result, ToolException)
    assert "administrator should check the code executor pods" in str(result)
    assert waited < 3
    session.run.assert_not_called()
    assert lock.acquire(blocking=False), "the failed wait left the pod lock held"
    lock.release()


def test_pod_lock_is_held_from_upload_to_export():
    """No other caller may take the pod, and so replace the session, while this step transfers files."""
    lock = threading.RLock()
    free_during = {}

    def another_thread_can_take_the_pod() -> bool:
        got = []

        def probe():
            got.append(lock.acquire(blocking=False))
            if got[0]:
                lock.release()

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()
        return got[0]

    def on_upload(*_args):
        free_during["upload"] = another_thread_can_take_the_pod()

    def on_export(*_args):
        free_during["export"] = another_thread_can_take_the_pod()
        return ["out.txt"]

    result, _, _, _, _ = _run(
        _tool(input_files=[MagicMock()]),
        [_session()],
        export_files=["out.txt"],
        lock=lock,
        on_upload=on_upload,
        on_export=on_export,
    )

    assert result.endswith("out.txt")
    assert free_during == {"upload": False, "export": False}
    assert another_thread_can_take_the_pod()
