# Copyright 2026 EPAM Systems, Inc. ("EPAM")
# Licensed under the Apache License, Version 2.0
"""Pre-execution validation runs through check_security_policy (EPMCDME-15108, AC1, AC5).

The real default policy runs through both entry points (code executor and workspace script runner),
which submit to ``BatchJobRunner`` (sandbox-jobs, the only execution path since EPMCDME-15425). Each
case asserts what reaches the Job boundary: ``BatchJobRunner.run`` for accepted code, nothing for
denied code.
"""

import os
from unittest.mock import MagicMock, patch

import pytest

from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
from codemie_tools.data_management.code_executor.models import ExecutionMode, SandboxMode
from codemie_tools.data_management.code_executor.run_observer import RunOutcome, SandboxFailure
from codemie_tools.data_management.workspace.workspace_script_runner import WorkspaceScriptRunner

JSON_DATA_CODE = (
    "import json\n"
    'data = json.loads(r"""{"cmd": "subprocess.run(\'ls\')", "expr": "eval(x)", "env": "os.environ[\'K\']"}""")\n'
    "print(len(data))\n"
)
RESTRICTED_CODE = 'import json\nos.system("ls")\n'

_EXECUTOR_RUNNER = "codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner"
_WORKSPACE_RUNNER = "codemie_tools.data_management.workspace.workspace_script_runner.BatchJobRunner"


def _fake_job_result() -> MagicMock:
    return MagicMock(exit_code=0, stdout="", stderr="", exported_files={}, changed_files={})


def _run_code_executor(code: str, runner_cls: MagicMock) -> str:
    tool = CodeExecutorTool(file_repository=MagicMock(name="file_repository"), execution_mode=ExecutionMode.SANDBOX)
    tool.config = tool.config.model_copy(update={"sandbox_mode": SandboxMode.JOBS, "creator_env": "codemie"})
    with (
        patch(_EXECUTOR_RUNNER, runner_cls),
        patch.object(tool, "_get_user_workdir", return_value="/home/codemie/u"),
        patch.object(tool, "_format_execution_result", return_value="ok"),
    ):
        return tool._execute_sandbox(code)


def _run_workspace_script(code: str, runner_cls: MagicMock) -> str:
    with patch.dict(os.environ, {"CODE_EXECUTOR_SANDBOX_MODE": SandboxMode.JOBS.value}):
        runner = WorkspaceScriptRunner(file_repository=MagicMock(), user_id="u", conversation_id="conv")
    with (
        patch(_WORKSPACE_RUNNER, runner_cls),
        patch.object(WorkspaceScriptRunner, "_get_user_workdir", return_value="/home/codemie/conv"),
        patch.object(WorkspaceScriptRunner, "_get_input_file_hashes", return_value={}),
        patch.object(WorkspaceScriptRunner, "_read_input_file_bytes", return_value={}),
        patch.object(WorkspaceScriptRunner, "_get_script_content", return_value=code),
        patch.object(WorkspaceScriptRunner, "_store_exported_bytes", return_value=[]),
        patch.object(WorkspaceScriptRunner, "_format_execution_result", return_value="ok"),
    ):
        return runner._execute_sandbox_script("script.py")


RUNNERS = [pytest.param(_run_code_executor, id="code_executor"), pytest.param(_run_workspace_script, id="workspace")]


def _runner_cls() -> MagicMock:
    runner_cls = MagicMock(name="BatchJobRunner")
    runner_cls.return_value.run.return_value = _fake_job_result()
    return runner_cls


@pytest.mark.parametrize("run", RUNNERS)
def test_json_data_inside_a_string_is_not_denied(run):
    runner_cls = _runner_cls()

    run(JSON_DATA_CODE, runner_cls)

    runner_cls.return_value.run.assert_called_once()


@pytest.mark.parametrize("run", RUNNERS)
def test_restricted_code_is_denied_with_fragment_line_and_column(run):
    runner_cls = _runner_cls()

    with pytest.raises(SandboxFailure) as raised:
        run(RESTRICTED_CODE, runner_cls)

    assert raised.value.outcome == RunOutcome.POLICY_DENIED
    message = str(raised.value)
    assert "(rendered code)" in message
    assert "at line 2, column 1" in message
    assert "os.system(" in message
    runner_cls.return_value.run.assert_not_called()


@pytest.mark.parametrize("run", RUNNERS)
def test_code_that_does_not_parse_is_denied(run):
    runner_cls = _runner_cls()

    with pytest.raises(SandboxFailure) as raised:
        run("def broken(:\n", runner_cls)

    assert raised.value.outcome == RunOutcome.POLICY_DENIED
    runner_cls.return_value.run.assert_not_called()
