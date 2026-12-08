# Copyright 2026 EPAM Systems, Inc. ("EPAM")
# Licensed under the Apache License, Version 2.0
"""Dispatch tests for CodeExecutorTool: every run goes through sandbox-jobs."""

import json
import os
import unittest
from unittest.mock import ANY, MagicMock, patch

from codemie_tools.base.file_object import FileObject
from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
from codemie_tools.data_management.code_executor.job_bridge import JobBridgeOptions, new_job_bridge_options
from codemie_tools.data_management.code_executor.tool_calling_limits import ToolCallingSettings
from codemie_tools.data_management.code_executor.run_observer import RunOutcome, SandboxFailure
from codemie_tools.data_management.code_executor.models import (
    ExecutionMode,
    SandboxMode,
)


def _make_tool(sandbox_mode: SandboxMode) -> CodeExecutorTool:
    file_repo = MagicMock(name="file_repository")
    tool = CodeExecutorTool(
        file_repository=file_repo,
        execution_mode=ExecutionMode.SANDBOX,
    )
    tool.config = tool.config.model_copy(update={"sandbox_mode": sandbox_mode, "creator_env": "codemie"})
    return tool


def _denial_marker(payload) -> str:
    return f"__CODEMIE_FS_DENIED__{json.dumps(payload)}\n"


class TestJobsOnlyDispatch(unittest.TestCase):
    """Code Executor always runs through sandbox-jobs; there is no shared fallback."""

    def test_print_hi_runs_via_jobs(self):
        tool = CodeExecutorTool(file_repository=MagicMock(name="file_repository"))

        with patch(
            "codemie_tools.data_management.code_executor.code_executor_tool.run_via_jobs", return_value="hi"
        ) as run_via_jobs:
            out = tool.execute('print("hi")')

        assert out == "hi"
        run_via_jobs.assert_called_once()

    def test_dispatch_has_no_shared_fallback(self):
        assert not hasattr(CodeExecutorTool, "_run_in_sandbox_with_retry")

    def test_environment_unavailable_lives_in_run_observer(self):
        from codemie_tools.data_management.code_executor.run_observer import environment_unavailable

        assert "unavailable" in environment_unavailable("detail")


class TestExecuteSandboxJobsMode(unittest.TestCase):
    """Verify _execute_sandbox runs through BatchJobRunner."""

    def test_jobs_mode_calls_batch_job_runner(self):
        tool = _make_tool(SandboxMode.JOBS)
        fake_result = MagicMock(stdout="hi\n", stderr="", exit_code=0, exported_files={})

        with (
            patch("codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner") as runner_cls,
            patch.object(tool, "_format_execution_result", return_value="hi") as fmt,
        ):
            runner_cls.return_value.run.return_value = fake_result
            out = tool.execute("print('hi')")

        runner_cls.assert_called_once_with(tool.config)
        guarded_code = runner_cls.return_value.run.call_args.args[0]
        assert "__CODEMIE_FS_DENIED__" in guarded_code
        assert "print('hi')" in guarded_code
        runner_kwargs = runner_cls.return_value.run.call_args.kwargs
        assert runner_kwargs == {
            "input_files": {},
            "export_files": None,
            "workdir": tool._get_user_workdir(),
            "sandbox_run": ANY,
        }
        fmt.assert_called_once_with(fake_result)
        assert out == "hi"

    def test_jobs_mode_delivers_user_input_only_in_the_uploaded_script(self):
        sentinel = "SECRET-PROMPT-SENTINEL"
        tool = _make_tool(SandboxMode.JOBS)
        tool.user_input = sentinel
        fake_result = MagicMock(stdout="", stderr="", exit_code=0, exported_files={})

        with (
            patch("codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner") as runner_cls,
            patch.object(tool, "_format_execution_result", return_value=""),
        ):
            runner_cls.return_value.run.return_value = fake_result
            tool.execute("print(1)")

        run = runner_cls.return_value.run
        assert f"'USER_INPUT': '{sentinel}'" in run.call_args.args[0]
        assert sentinel not in repr(runner_cls.call_args) + repr(run.call_args.kwargs)

    def test_jobs_mode_passes_input_file_bytes_to_runner(self):
        tool = _make_tool(SandboxMode.JOBS)
        fake_file = MagicMock(name="data.csv", owner="u", mime_type="text/csv")
        fake_file.name = "data.csv"
        tool.input_files = [fake_file]
        fake_result = MagicMock(stdout="", stderr="", exit_code=0, exported_files={})

        with (
            patch("codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner") as runner_cls,
            patch.object(tool, "_format_execution_result", return_value=""),
            patch.object(tool, "_read_input_file_bytes", return_value={"data.csv": b"a,b\n1,2\n"}) as reader,
        ):
            runner_cls.return_value.run.return_value = fake_result
            tool.execute("print('hi')")

        reader.assert_called_once_with([fake_file])
        guarded_code = runner_cls.return_value.run.call_args.args[0]
        assert "__CODEMIE_FS_DENIED__" in guarded_code
        assert "print('hi')" in guarded_code
        assert runner_cls.return_value.run.call_args.kwargs == {
            "input_files": {"data.csv": b"a,b\n1,2\n"},
            "export_files": None,
            "workdir": tool._get_user_workdir(),
            "sandbox_run": ANY,
        }

    def test_jobs_mode_stores_exported_files_via_export_service(self):
        tool = _make_tool(SandboxMode.JOBS)
        fake_result = MagicMock(
            stdout="",
            stderr="",
            exit_code=0,
            exported_files={"out.txt": b"contents"},
        )

        with (
            patch("codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner") as runner_cls,
            patch.object(tool, "_format_execution_result", return_value="ok"),
            patch.object(
                tool,
                "_store_exported_bytes",
                return_value=[" File 'out.txt', URL `sandbox:/v1/files/abc`"],
            ) as store,
        ):
            runner_cls.return_value.run.return_value = fake_result
            out = tool.execute("print('hi')", export_files=["out.txt"])

        guarded_code = runner_cls.return_value.run.call_args.args[0]
        assert "__CODEMIE_FS_DENIED__" in guarded_code
        assert "print('hi')" in guarded_code
        assert runner_cls.return_value.run.call_args.kwargs == {
            "input_files": {},
            "export_files": ["out.txt"],
            "workdir": tool._get_user_workdir(),
            "sandbox_run": ANY,
        }
        store.assert_called_once_with({"out.txt": b"contents"})
        assert "sandbox:/v1/files/abc" in out

    def test_jobs_mode_logs_guard_denials_from_result_streams(self):
        tool = _make_tool(SandboxMode.JOBS)
        fake_result = MagicMock(
            stdout="",
            stderr='__CODEMIE_FS_DENIED__{"operation":"open","path":"../x","reason":"outside_workspace"}\n',
            exit_code=0,
            exported_files={},
        )

        with (
            patch("codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner") as runner_cls,
            patch.object(tool, "_format_execution_result", return_value="ok"),
            patch.object(tool, "_log_guard_denials") as log_denials,
        ):
            runner_cls.return_value.run.return_value = fake_result
            out = tool.execute("print('hi')")

        log_denials.assert_called_once_with(fake_result.stdout, fake_result.stderr, workdir=tool._get_user_workdir())
        assert out == "ok"


class TestReadInputFileBytes(unittest.TestCase):
    """Files that already carry content are not re-read by their sandbox path (EPMCDME-15558)."""

    def test_carried_content_is_used_without_re_reading(self):
        repository = MagicMock()
        tool = CodeExecutorTool(file_repository=repository, user_id="u")
        file_object = FileObject(
            name="skills/foo-12345678/a.py", owner="skill-x", mime_type="text/x-python", content=b"print(1)"
        )

        result = tool._read_input_file_bytes([file_object])

        repository.read_file.assert_not_called()
        assert result == {"skills/foo-12345678/a.py": b"print(1)"}

    def test_file_without_content_is_read_from_the_repository(self):
        repository = MagicMock()
        repository.read_file.return_value = FileObject(name="a.py", owner="o", mime_type="text/plain", content=b"x")
        tool = CodeExecutorTool(file_repository=repository, user_id="u")

        result = tool._read_input_file_bytes([FileObject(name="a.py", owner="o", mime_type="text/plain")])

        repository.read_file.assert_called_once_with(file_name="a.py", owner="o", mime_type="text/plain")
        assert result == {"a.py": b"x"}


class TestGuardDenialLogging(unittest.TestCase):
    def test_ignores_customer_forged_markers_from_stdout(self):
        tool = _make_tool(SandboxMode.JOBS)
        marker = _denial_marker(
            {
                "operation": "open",
                "path": "../forged",
                "reason": "outside_workspace",
            }
        )

        with patch("codemie_tools.data_management.code_executor.code_executor_tool.logger.info") as info:
            tool._log_guard_denials(marker, "", workdir="/home/codemie/u")

        info.assert_not_called()

    def test_logs_valid_stderr_marker_with_configured_sandbox_mode(self):
        tool = _make_tool(SandboxMode.JOBS)
        tool.user_id = "user-1"
        marker = _denial_marker(
            {
                "operation": "open",
                "path": "../secret.txt",
                "reason": "outside_workspace",
            }
        )

        with patch("codemie_tools.data_management.code_executor.code_executor_tool.logger.info") as info:
            tool._log_guard_denials("", marker, workdir="/home/codemie/u")

        info.assert_called_once_with(
            "filesystem_access_denied: sandbox_mode=%s user_id=%s workdir=%s "
            "operation=%s reason=%s count=%d paths=[%s] created_by_env=%s domain=code_executor",
            "sandbox-jobs",
            "user-1",
            "/home/codemie/u",
            "open",
            "outside_workspace",
            1,
            "../secret.txt",
            "codemie",
        )

    def test_groups_repeated_denials_with_same_operation_and_reason_into_one_line(self):
        tool = _make_tool(SandboxMode.JOBS)
        tool.user_id = "user-1"
        paths = [
            "/opt/venv/lib/python3.12/site-packages/pymupdf/__init__.py",
            "/usr/lib/python312.zip/__init__.py",
            "/usr/lib/python3.12/__init__.py",
            "/usr/lib/python3.12/lib-dynload/__init__.py",
        ]
        marker = "".join(
            _denial_marker({"operation": "io.open", "path": path, "reason": "absolute_path"}) for path in paths
        )

        with patch("codemie_tools.data_management.code_executor.code_executor_tool.logger.info") as info:
            tool._log_guard_denials("", marker, workdir="/home/codemie/u")

        info.assert_called_once_with(
            "filesystem_access_denied: sandbox_mode=%s user_id=%s workdir=%s "
            "operation=%s reason=%s count=%d paths=[%s] created_by_env=%s domain=code_executor",
            "sandbox-jobs",
            "user-1",
            "/home/codemie/u",
            "io.open",
            "absolute_path",
            4,
            ", ".join(paths[:3]) + ", +1 more",
            "codemie",
        )

    def test_groups_denials_separately_by_operation_and_reason(self):
        tool = _make_tool(SandboxMode.JOBS)
        tool.user_id = "user-1"
        marker = _denial_marker(
            {"operation": "io.open", "path": "/etc/passwd", "reason": "absolute_path"}
        ) + _denial_marker({"operation": "os.stat", "path": "/etc/shadow", "reason": "outside_workspace"})

        with patch("codemie_tools.data_management.code_executor.code_executor_tool.logger.info") as info:
            tool._log_guard_denials("", marker, workdir="/home/codemie/u")

        assert info.call_count == 2

    def test_jobs_mode_validation_logs_created_by_env_on_block(self):
        from langchain_core.tools import ToolException

        tool = _make_tool(SandboxMode.JOBS)
        tool.user_id = "user-1"
        tool.security_policy = MagicMock(name="security_policy")
        violation = MagicMock()
        violation.severity.name = "HIGH"
        violation.description = "blocked import"

        with patch(
            "codemie_tools.data_management.code_executor.code_executor_tool.check_security_policy",
            return_value=(False, [violation]),
        ):
            with patch("codemie_tools.data_management.code_executor.code_executor_tool.logger.warning") as warn:
                with self.assertRaises(ToolException):
                    tool._validate_code_security_policy("import os")

        warn.assert_called_once()
        assert "created_by_env=codemie" in warn.call_args[0][0]

    def test_rejects_malformed_or_untrusted_stderr_markers(self):
        tool = _make_tool(SandboxMode.JOBS)
        invalid_payloads = [
            "not-json",
            json.dumps(["open", "../x", "outside_workspace"]),
            json.dumps({"operation": "open", "path": "../x"}),
            json.dumps(
                {
                    "operation": "open",
                    "path": "../x",
                    "reason": "outside_workspace",
                    "unexpected": "customer-controlled",
                }
            ),
            json.dumps({"operation": 1, "path": "../x", "reason": "outside_workspace"}),
            json.dumps({"operation": "open", "path": ["../x"], "reason": "outside_workspace"}),
            json.dumps({"operation": "open", "path": "../x", "reason": False}),
            json.dumps({"operation": "", "path": "../x", "reason": "outside_workspace"}),
            json.dumps({"operation": "o" * 129, "path": "../x", "reason": "outside_workspace"}),
            json.dumps({"operation": "open", "path": "p" * 4097, "reason": "outside_workspace"}),
            json.dumps({"operation": "open", "path": "../x", "reason": "r" * 129}),
        ]

        for payload in invalid_payloads:
            with self.subTest(payload=payload[:80]):
                with patch("codemie_tools.data_management.code_executor.code_executor_tool.logger.info") as info:
                    tool._log_guard_denials(
                        "",
                        f"__CODEMIE_FS_DENIED__{payload}\n",
                        workdir="/home/codemie/u",
                    )

                info.assert_not_called()


def _make_workspace_runner(sandbox_mode: SandboxMode, bridge: JobBridgeOptions | None = None):
    """A real runner built through its constructor, with the sandbox mode taken from the environment as in production."""
    from codemie_tools.data_management.workspace.workspace_script_runner import WorkspaceScriptRunner

    with patch.dict(os.environ, {"CODE_EXECUTOR_SANDBOX_MODE": sandbox_mode.value}):
        return WorkspaceScriptRunner(file_repository=MagicMock(), user_id="u", conversation_id="conv", bridge=bridge)


class TestWorkspaceScriptRunnerJobsMode(unittest.TestCase):
    """Workspace script runner routes to BatchJobRunner under sandbox-jobs mode."""

    def test_workspace_script_jobs_mode_calls_batch_job_runner(self):
        from codemie_tools.data_management.workspace.workspace_script_runner import (
            WorkspaceScriptRunner,
        )

        runner = _make_workspace_runner(SandboxMode.JOBS)
        config = runner.config

        fake_result = MagicMock(stdout="ok\n", stderr="", exit_code=0, exported_files={}, changed_files={})

        with (
            patch("codemie_tools.data_management.workspace.workspace_script_runner.BatchJobRunner") as runner_cls,
            patch.object(WorkspaceScriptRunner, "_get_user_workdir", return_value="/home/codemie/conv"),
            patch.object(WorkspaceScriptRunner, "_get_script_content", return_value="print('x')"),
            patch.object(WorkspaceScriptRunner, "_validate_code_security_policy", return_value=None),
            patch.object(WorkspaceScriptRunner, "_get_input_file_hashes", return_value={}),
            patch.object(WorkspaceScriptRunner, "_read_input_file_bytes", return_value={}),
            patch.object(WorkspaceScriptRunner, "_format_execution_result", return_value="ok"),
            patch.object(WorkspaceScriptRunner, "_store_exported_bytes", return_value=[]),
            patch.object(WorkspaceScriptRunner, "_log_execution_timing", return_value=None),
        ):
            runner_cls.return_value.run.return_value = fake_result
            out = runner._execute_sandbox_script("script.py")

        runner_cls.assert_called_once_with(config)
        guarded_code = runner_cls.return_value.run.call_args.args[0]
        assert "__CODEMIE_FS_DENIED__" in guarded_code
        assert "runpy.run_path" in guarded_code
        assert "script.py" in guarded_code
        assert runner_cls.return_value.run.call_args.kwargs == {
            "input_files": {},
            "export_files": None,
            "workdir": "/home/codemie/conv",
            "baseline_hashes": {},
            "bridge": None,
            "sandbox_run": None,
        }
        assert out == "ok"

    def test_workspace_script_jobs_mode_with_tool_calling_passes_bridge_options(self):
        from codemie_tools.data_management.workspace.workspace_script_runner import (
            WorkspaceScriptRunner,
        )

        runner = _make_workspace_runner(
            SandboxMode.JOBS, bridge=new_job_bridge_options(ToolCallingSettings(run_timeout_seconds=120.0))
        )

        fake_result = MagicMock(stdout="ok\n", stderr="", exit_code=0, exported_files={}, changed_files={})

        with (
            patch("codemie_tools.data_management.workspace.workspace_script_runner.BatchJobRunner") as runner_cls,
            patch.object(WorkspaceScriptRunner, "_get_user_workdir", return_value="/home/codemie/conv"),
            patch.object(WorkspaceScriptRunner, "_get_script_content", return_value="print('x')"),
            patch.object(WorkspaceScriptRunner, "_validate_code_security_policy", return_value=None),
            patch.object(WorkspaceScriptRunner, "_get_input_file_hashes", return_value={}),
            patch.object(WorkspaceScriptRunner, "_read_input_file_bytes", return_value={}),
            patch.object(WorkspaceScriptRunner, "_format_execution_result", return_value="ok"),
            patch.object(WorkspaceScriptRunner, "_store_exported_bytes", return_value=[]),
            patch.object(WorkspaceScriptRunner, "_log_execution_timing", return_value=None),
        ):
            runner_cls.return_value.run.return_value = fake_result
            runner._execute_sandbox_script("script.py")

        run_kwargs = runner_cls.return_value.run.call_args.kwargs
        assert run_kwargs["bridge"].exchange_dir.startswith(".codemie_bridge/")
        assert run_kwargs["bridge"].settings.run_timeout_seconds == 120.0
        assert {"input_files", "export_files", "workdir", "baseline_hashes"} <= set(run_kwargs)


class TestCapacityMetrics(unittest.TestCase):
    """execute() reports the run's capacity facts, whatever the ending."""

    def setUp(self):
        from codemie.service.monitoring.code_execution_monitoring_service import CodeExecutionMonitoringService
        from codemie_tools.base.execution_timing import sandbox_run_sinks

        sandbox_run_sinks.clear()
        CodeExecutionMonitoringService.register()
        self.addCleanup(sandbox_run_sinks.clear)

    def _tool(self, sandbox_mode: SandboxMode = SandboxMode.JOBS) -> CodeExecutorTool:
        tool = _make_tool(sandbox_mode)
        tool.user_id = "u-1"
        tool.metadata = {"agent_name": "asst", "llm_model": "gpt", "user_name": "User", "assistant_id": "a-1"}
        return tool

    def test_a_finished_run_is_reported_with_the_tool_the_mode_and_the_dimensions(self):
        tool = self._tool()
        with (
            patch.object(tool, "_execute_sandbox", return_value="ok") as run,
            patch(
                "codemie.service.monitoring.code_execution_monitoring_service.CodeExecutionMonitoringService.send_run"
            ) as send_run,
        ):
            tool.execute("print(1)")

        sandbox_run = run.call_args.args[2]
        kwargs = send_run.call_args.kwargs
        assert kwargs["sandbox_run"] is sandbox_run
        assert kwargs["tool_name"] == tool.name
        assert kwargs["sandbox_mode"] == "sandbox-jobs"
        assert kwargs["dimensions"]["user_id"] == "u-1"
        assert kwargs["dimensions"]["assistant_id"] == "a-1"

    def test_a_failed_run_is_reported_too(self):
        tool = self._tool()
        with (
            patch.object(tool, "_execute_sandbox", side_effect=RuntimeError("boom")),
            patch(
                "codemie.service.monitoring.code_execution_monitoring_service.CodeExecutionMonitoringService.send_run"
            ) as send_run,
        ):
            with self.assertRaises(RuntimeError):
                tool.execute("print(1)")

        send_run.assert_called_once()
        assert send_run.call_args.kwargs["sandbox_mode"] == "sandbox-jobs"

    def test_a_jobs_run_hands_the_observer_to_the_job_runner(self):
        tool = self._tool()
        fake_result = MagicMock(stdout="", stderr="", exit_code=0, exported_files={})
        with (
            patch("codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner") as runner_cls,
            patch.object(tool, "_format_execution_result", return_value=""),
            patch(
                "codemie.service.monitoring.code_execution_monitoring_service.CodeExecutionMonitoringService.send_run"
            ) as send_run,
        ):
            runner_cls.return_value.run.return_value = fake_result
            tool.execute("print(1)")

        assert runner_cls.return_value.run.call_args.kwargs["sandbox_run"] is send_run.call_args.kwargs["sandbox_run"]


class TestRunOutcomeAndTiming(unittest.TestCase):
    """execute() hands the metrics the run's outcome and how long the whole run took."""

    def setUp(self):
        from codemie.service.monitoring.code_execution_monitoring_service import CodeExecutionMonitoringService
        from codemie_tools.base.execution_timing import sandbox_run_sinks

        sandbox_run_sinks.clear()
        CodeExecutionMonitoringService.register()
        self.addCleanup(sandbox_run_sinks.clear)

    def _tool(self) -> CodeExecutorTool:
        return _make_tool(SandboxMode.JOBS)

    def _send_run(self):
        return patch(
            "codemie.service.monitoring.code_execution_monitoring_service.CodeExecutionMonitoringService.send_run"
        )

    def test_the_run_is_timed_from_start_to_finish(self):
        tool = self._tool()
        with patch.object(tool, "_execute_sandbox", return_value="ok"), self._send_run() as send_run:
            tool.execute("print(1)")

        assert send_run.call_args.kwargs["elapsed_seconds"] >= 0
        assert send_run.call_args.kwargs["sandbox_run"].outcome.value == "ok"

    def test_a_failure_names_how_the_run_ended(self):
        tool = self._tool()
        failure = SandboxFailure("never ran", RunOutcome.TIMEOUT)
        with patch.object(tool, "_execute_sandbox", side_effect=failure), self._send_run() as send_run:
            with self.assertRaises(SandboxFailure):
                tool.execute("print(1)")

        assert send_run.call_args.kwargs["sandbox_run"].outcome is RunOutcome.TIMEOUT

    def test_any_other_exception_is_a_plain_error(self):
        tool = self._tool()
        with patch.object(tool, "_execute_sandbox", side_effect=RuntimeError("boom")), self._send_run() as send_run:
            with self.assertRaises(RuntimeError):
                tool.execute("print(1)")

        assert send_run.call_args.kwargs["sandbox_run"].outcome is RunOutcome.ERROR

    def test_code_refused_by_the_security_policy_is_policy_denied_and_keeps_its_message(self):
        tool = self._tool()
        with (
            patch.object(
                tool, "_validate_code_security_policy", side_effect=SandboxFailure("blocked", RunOutcome.POLICY_DENIED)
            ),
            self._send_run() as send_run,
        ):
            with self.assertRaisesRegex(SandboxFailure, "blocked"):
                tool.execute("import os")

        assert send_run.call_args.kwargs["sandbox_run"].outcome is RunOutcome.POLICY_DENIED

    def test_the_real_policy_check_raises_policy_denied(self):
        tool = self._tool()
        with patch(
            "codemie_tools.data_management.code_executor.code_executor_tool.check_security_policy",
            return_value=(False, [MagicMock(severity=MagicMock(name="HIGH"), description="os use")]),
        ):
            with self.assertRaises(SandboxFailure) as raised:
                tool._validate_code_security_policy("import os")

        assert raised.exception.outcome is RunOutcome.POLICY_DENIED


class TestSandboxRunReport(unittest.TestCase):
    """The tool needs no knowledge of metrics: it hands the run to whatever sink was added."""

    def test_the_run_reaches_a_sink_with_the_tool_the_mode_and_the_identity(self):
        from codemie_tools.base.execution_timing import sandbox_run_sinks

        heard = []
        sandbox_run_sinks.clear()
        sandbox_run_sinks.add(heard.append)
        self.addCleanup(sandbox_run_sinks.clear)
        tool = _make_tool(SandboxMode.JOBS)
        tool.user_id = "u-1"
        tool.metadata = {"agent_name": "asst"}

        with patch.object(tool, "_execute_sandbox", return_value="ok"):
            tool.execute("print(1)")

        (report,) = heard
        assert report.tool_name == tool.name
        assert report.sandbox_mode == "sandbox-jobs"
        assert report.user_id == "u-1"
        assert report.metadata == {"agent_name": "asst"}


class TestCancelledRun(unittest.TestCase):
    """A cancelled run (a BaseException, not an Exception) ends with the outcome `error`, not `ok`."""

    def test_a_cancelled_run_is_not_reported_as_ok(self):
        from codemie_tools.base.execution_timing import sandbox_run_sinks

        heard = []
        sandbox_run_sinks.clear()
        sandbox_run_sinks.add(heard.append)
        self.addCleanup(sandbox_run_sinks.clear)
        tool = _make_tool(SandboxMode.JOBS)

        with patch.object(tool, "_execute_sandbox", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                tool.execute("print(1)")

        (report,) = heard
        assert report.sandbox_run.outcome.value == "error"
