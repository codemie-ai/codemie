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

from collections.abc import Mapping
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
import json
import unittest

from codemie.service.script_tool_calls.token_count import count_tokens
from codemie.rest_api.models.agent_workspace import (
    ExecuteWorkspaceScriptResponse,
    WorkspaceFileItemResponse,
)
from codemie.rest_api.security.user import User
from codemie.service.script_tool_calls.context import ScriptScopeKind, ScriptToolRegistry
from codemie.service.script_tool_calls.observer import ScriptRunObserver
from codemie_tools.base.artifact_publishing import PublishContext, PublishResult
from codemie_tools.base.file_object import FileObject
from codemie_tools.data_management.code_executor.models import (
    CodeExecutorConfig,
    ExecutionMode,
    SandboxMode,
)
from codemie_tools.data_management.code_executor.runtime_sdk.codemie_runtime_sdk import BRIDGE_DIR_NAME
from codemie_tools.data_management.code_executor.job_bridge import JobBridgeOptions, new_job_bridge_options
from codemie_tools.data_management.code_executor.tool_call_protocol import CallOutcome, ToolCallHandler
from codemie_tools.data_management.code_executor.tool_calling_limits import ToolCallingSettings
from codemie_tools.data_management.workspace.execute_workspace_script_tool import ExecuteWorkspaceScriptTool
from codemie_tools.data_management.workspace.workspace_script_runner import WorkspaceScriptRunner

_MODULE = "codemie_tools.data_management.workspace.workspace_script_runner"
_TOOL = "codemie_tools.data_management.workspace.execute_workspace_script_tool"


def _make_file_item() -> WorkspaceFileItemResponse:
    return WorkspaceFileItemResponse(
        path="src/foo.py",
        mime_type="text/x-python",
        checksum="abc123",
        size=42,
        version=1,
        update_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


class TestExecuteWorkspaceScriptToolDumpJson(unittest.TestCase):
    def _make_tool(self) -> ExecuteWorkspaceScriptTool:
        return ExecuteWorkspaceScriptTool.__new__(ExecuteWorkspaceScriptTool)

    def test_checksum_excluded_from_workspace_files_in_response(self):
        tool = self._make_tool()
        response = ExecuteWorkspaceScriptResponse(
            message="ok",
            output="done",
            workspace_files=[_make_file_item()],
        )
        result = json.loads(tool._dump_json(response))
        self.assertNotIn("checksum", result["workspace_files"][0])

    def test_output_field_still_present(self):
        tool = self._make_tool()
        response = ExecuteWorkspaceScriptResponse(
            message="ok",
            output="script output",
            workspace_files=[],
        )
        result = json.loads(tool._dump_json(response))
        self.assertEqual(result["output"], "script output")

    def test_path_and_size_present_in_workspace_files(self):
        tool = self._make_tool()
        response = ExecuteWorkspaceScriptResponse(
            message="ok",
            output="",
            workspace_files=[_make_file_item()],
        )
        result = json.loads(tool._dump_json(response))
        file_entry = result["workspace_files"][0]
        self.assertEqual(file_entry["path"], "src/foo.py")
        self.assertEqual(file_entry["size"], 42)


class TestBuildScriptWrapperForwardsResourceLimits(unittest.TestCase):
    """_build_script_wrapper must pass config-controlled limits to the guard builder."""

    def _runner_with_config(self, max_threads: int, max_open_files: int) -> WorkspaceScriptRunner:
        runner = MagicMock(spec=WorkspaceScriptRunner)
        runner.config = CodeExecutorConfig(max_threads=max_threads, max_open_files=max_open_files)
        runner._build_script_wrapper = WorkspaceScriptRunner._build_script_wrapper.__get__(runner)
        return runner

    def test_forwards_max_threads(self):
        runner = self._runner_with_config(max_threads=16, max_open_files=128)
        with patch(
            "codemie_tools.data_management.workspace.workspace_script_runner.build_guarded_workspace_script"
        ) as mock_build:
            mock_build.return_value = "script"
            runner._build_script_wrapper("script.py", "/workspace")
            _, kwargs = mock_build.call_args
            self.assertEqual(kwargs["max_threads"], 16)

    def test_forwards_max_open_files(self):
        runner = self._runner_with_config(max_threads=16, max_open_files=128)
        with patch(
            "codemie_tools.data_management.workspace.workspace_script_runner.build_guarded_workspace_script"
        ) as mock_build:
            mock_build.return_value = "script"
            runner._build_script_wrapper("script.py", "/workspace")
            _, kwargs = mock_build.call_args
            self.assertEqual(kwargs["max_open_files"], 128)

    def test_forwards_the_sdk_config_when_given(self):
        runner = self._runner_with_config(max_threads=16, max_open_files=128)
        sdk_config = {"exchange_dir": ".codemie_bridge/1-a", "run_seconds": 180.0, "max_payload_bytes": 1000}
        with patch(
            "codemie_tools.data_management.workspace.workspace_script_runner.build_guarded_workspace_script"
        ) as mock_build:
            mock_build.return_value = "script"
            runner._build_script_wrapper("script.py", "/workspace", sdk_config=sdk_config)
            _, kwargs = mock_build.call_args
            self.assertEqual(kwargs["sdk_config"], sdk_config)

    def test_sdk_config_defaults_to_none(self):
        runner = self._runner_with_config(max_threads=16, max_open_files=128)
        with patch(
            "codemie_tools.data_management.workspace.workspace_script_runner.build_guarded_workspace_script"
        ) as mock_build:
            mock_build.return_value = "script"
            runner._build_script_wrapper("script.py", "/workspace")
            _, kwargs = mock_build.call_args
            self.assertIsNone(kwargs["sdk_config"])

    def test_non_default_config_values_are_forwarded(self):
        runner = self._runner_with_config(max_threads=8, max_open_files=256)
        with patch(
            "codemie_tools.data_management.workspace.workspace_script_runner.build_guarded_workspace_script"
        ) as mock_build:
            mock_build.return_value = "script"
            runner._build_script_wrapper("run.py", "/sandbox")
            _, kwargs = mock_build.call_args
            self.assertEqual(kwargs["max_threads"], 8)
            self.assertEqual(kwargs["max_open_files"], 256)


def _script_file() -> FileObject:
    return FileObject(
        name="script.py",
        path="script.py",
        mime_type="text/x-python",
        owner="u",
        content="print('x')",
    )


def _make_runner(
    *,
    sandbox_mode: SandboxMode = SandboxMode.JOBS,
    bridge: JobBridgeOptions | None = None,
) -> WorkspaceScriptRunner:
    """A runner with a chat-uploaded script and a deterministic executor config."""
    runner = WorkspaceScriptRunner(
        file_repository=MagicMock(name="file_repository"),
        user_id="u",
        input_files=[_script_file()],
        execution_mode=ExecutionMode.SANDBOX,
        conversation_id="conv",
        bridge=bridge,
    )
    runner.config = runner.config.model_copy(
        update={
            "sandbox_mode": sandbox_mode,
            "namespace": "ns-test",
            "creator_env": "codemie",
        }
    )
    return runner


class TestRunnerIsJobsOnly(unittest.TestCase):
    def test_workspace_script_always_uses_jobs(self):
        runner = _make_runner()
        with (
            patch.object(WorkspaceScriptRunner, "_ensure_executor_configured"),
            patch.object(WorkspaceScriptRunner, "_validate_export_paths"),
            patch.object(WorkspaceScriptRunner, "_execute_sandbox_script_jobs", return_value="ok") as jobs,
        ):
            result = runner.execute_script("main.py")

        self.assertEqual(result, "ok")
        jobs.assert_called_once()

    def test_shared_helpers_removed(self):
        self.assertFalse(hasattr(WorkspaceScriptRunner, "_collect_sandbox_changed_files"))
        self.assertFalse(hasattr(WorkspaceScriptRunner, "_get_sandbox_file_snapshot"))

    def test_the_runner_has_no_leftover_of_the_removed_tool_calling_fields(self):
        runner = _make_runner()

        self.assertFalse(hasattr(runner, "tool_calling_timeout"))
        self.assertFalse(hasattr(runner, "tool_call_handlers"))
        self.assertIsNone(runner.bridge)


class TestJobsModeToolCalling(unittest.TestCase):
    def _run_jobs(
        self,
        settings: ToolCallingSettings | None,
        handlers: Mapping[str, ToolCallHandler] | None = None,
    ) -> tuple[MagicMock, MagicMock]:
        runner = _make_runner(
            sandbox_mode=SandboxMode.JOBS,
            bridge=None if settings is None else new_job_bridge_options(settings, handlers),
        )
        fake_result = MagicMock(stdout="ok\n", stderr="", exit_code=0, exported_files={}, changed_files={})
        with (
            patch(f"{_MODULE}.BatchJobRunner") as job_runner,
            patch(f"{_MODULE}.build_guarded_workspace_script", return_value="WRAPPER") as build_guard,
            patch.object(WorkspaceScriptRunner, "_get_user_workdir", return_value="/home/codemie/u/conv"),
            patch.object(WorkspaceScriptRunner, "_validate_code_security_policy", return_value=None),
            patch.object(WorkspaceScriptRunner, "_store_exported_bytes", return_value=[]),
            patch.object(WorkspaceScriptRunner, "_format_execution_result", return_value="ok"),
        ):
            job_runner.return_value.run.return_value = fake_result
            runner._execute_sandbox_script("script.py")
        return job_runner, build_guard

    def test_enabled_passes_the_bridge_options_to_the_job_runner(self):
        settings = ToolCallingSettings(run_timeout_seconds=120.0)

        job_runner, build_guard = self._run_jobs(settings)

        bridge = job_runner.return_value.run.call_args.kwargs["bridge"]
        sdk_config = build_guard.call_args.kwargs["sdk_config"]
        self.assertTrue(bridge.exchange_dir.startswith(f"{BRIDGE_DIR_NAME}/"))
        self.assertEqual(sdk_config["exchange_dir"], bridge.exchange_dir)
        self.assertIs(bridge.settings, settings)

    def test_the_sdk_config_is_built_by_the_settings(self):
        settings = ToolCallingSettings(run_timeout_seconds=120.0, max_payload_bytes=1000)

        job_runner, build_guard = self._run_jobs(settings)

        bridge = job_runner.return_value.run.call_args.kwargs["bridge"]
        self.assertEqual(build_guard.call_args.kwargs["sdk_config"], settings.sdk_config(bridge.exchange_dir, 30.0))

    def test_enabled_passes_the_larger_of_the_script_timeout_and_the_limit_as_the_run_seconds(self):
        for limit, expected in ((120.0, 120.0), (10.0, 30.0)):
            with self.subTest(limit=limit):
                _, build_guard = self._run_jobs(ToolCallingSettings(run_timeout_seconds=limit))

                self.assertEqual(build_guard.call_args.kwargs["sdk_config"]["run_seconds"], expected)

    def test_disabled_passes_no_sdk_config_and_no_bridge_options(self):
        job_runner, build_guard = self._run_jobs(None)

        self.assertIsNone(build_guard.call_args.kwargs["sdk_config"])
        self.assertIsNone(job_runner.return_value.run.call_args.kwargs["bridge"])

    def test_enabled_without_handlers_passes_no_handlers_in_the_bridge_options(self):
        job_runner, _ = self._run_jobs(ToolCallingSettings())

        self.assertIsNone(job_runner.return_value.run.call_args.kwargs["bridge"].handlers)

    def test_enabled_passes_the_runner_tool_call_handlers_in_the_bridge_options(self):
        handlers: Mapping[str, ToolCallHandler] = {"tool.call": lambda _params: {"ok": True}}

        job_runner, _ = self._run_jobs(ToolCallingSettings(), handlers)

        self.assertIs(job_runner.return_value.run.call_args.kwargs["bridge"].handlers, handlers)


class TestExecuteToolRunContext(unittest.TestCase):
    def _tool(self, script_registry: ScriptToolRegistry | None) -> tuple[ExecuteWorkspaceScriptTool, MagicMock]:
        service = MagicMock()
        service.execute_workspace_script.return_value = {"message": "ok"}
        tool = ExecuteWorkspaceScriptTool(
            conversation_id="conv-1",
            user=User(id="user-1", auth_token=None),
            workspace_service=service,
            workspace_id="ws-1",
            script_registry=script_registry,
        )
        return tool, service

    def test_passes_the_registry_context_to_the_service(self):
        registry = ScriptToolRegistry(User(id="user-1", auth_token=None))
        fake = MagicMock()
        fake.name = "some_tool"
        registry.fill([fake])
        tool, service = self._tool(registry)

        tool.execute("run.py")

        run_context = service.execute_workspace_script.call_args.kwargs["run_context"]
        self.assertIs(run_context.scope_kind, ScriptScopeKind.ASSISTANT)
        self.assertEqual({t.name for t in run_context.scope.callable_tools()}, {"some_tool"})

    def test_without_a_registry_passes_a_context_that_refuses_every_call(self):
        tool, service = self._tool(None)

        tool.execute("run.py")

        run_context = service.execute_workspace_script.call_args.kwargs["run_context"]
        self.assertIs(run_context.scope_kind, ScriptScopeKind.NONE)
        self.assertEqual(run_context.user.id, "user-1")
        self.assertEqual(run_context.scope.callable_tools(), ())

    def test_creates_an_observer_and_passes_it_to_the_service(self):
        tool, service = self._tool(None)

        tool.execute("run.py")

        self.assertIsInstance(service.execute_workspace_script.call_args.kwargs["observer"], ScriptRunObserver)

    def test_each_run_gets_its_own_observer(self):
        tool, service = self._tool(None)

        tool.execute("run.py")
        tool.execute("run.py")

        observers = [c.kwargs["observer"] for c in service.execute_workspace_script.call_args_list]
        self.assertIsNot(observers[0], observers[1])

    def test_the_context_is_built_from_the_tool_metadata(self):
        registry = ScriptToolRegistry(User(id="user-1", auth_token=None))
        registry.fill([])
        tool, service = self._tool(registry)
        tool.metadata = {"agent_name": "my-assistant", "llm_model": "gpt-x", "project": "proj"}

        tool.execute("run.py")

        run_context = service.execute_workspace_script.call_args.kwargs["run_context"]
        self.assertEqual(
            (run_context.assistant_name, run_context.llm_model, run_context.project),
            ("my-assistant", "gpt-x", "proj"),
        )

    def test_passes_the_settings_the_tool_was_built_with_to_the_service(self):
        settings = ToolCallingSettings(run_timeout_seconds=90.0)
        tool, service = self._tool(None)
        tool.tool_calling = settings

        tool.execute("run.py")

        self.assertIs(service.execute_workspace_script.call_args.kwargs["tool_calling"], settings)

    def test_a_tool_built_with_tool_calling_off_passes_none(self):
        tool, service = self._tool(None)

        tool.execute("run.py")

        self.assertIsNone(service.execute_workspace_script.call_args.kwargs["tool_calling"])


_ARGS_TEXT = json.dumps({"script_path": "run.py", "export_files": None}, ensure_ascii=False)
_SCRIPT_CODE = "print('hello')"


class TestScriptToolTokenEstimate(unittest.TestCase):
    def _tool(self, registry: ScriptToolRegistry | None):
        service = MagicMock()
        service.execute_workspace_script.return_value = {"message": "ok"}
        service.get_file_content.return_value = MagicMock(content=_SCRIPT_CODE, is_binary=False)
        tool = ExecuteWorkspaceScriptTool(
            conversation_id="conv-1",
            user=User(id="user-1", auth_token=None),
            workspace_service=service,
            workspace_id="ws-1",
            script_registry=registry,
        )
        return tool, service

    def _assistant_registry(self) -> ScriptToolRegistry:
        registry = ScriptToolRegistry(User(id="user-1", auth_token=None))
        registry.fill([])
        return registry

    def test_emits_the_script_tool_estimate_for_an_assistant_run(self):
        tool, service = self._tool(self._assistant_registry())

        def run(**kwargs):
            kwargs["observer"].on_settled(CallOutcome("c1", "tool.call", "t", None, 0.1, 4, 1, 4, delivered=True))
            return {"message": "ok"}

        service.execute_workspace_script.side_effect = run
        with patch(f"{_TOOL}.emit_savings") as emit:
            result = tool.execute("run.py")

        emit.assert_called_once()
        snapshot, context = emit.call_args.args
        self.assertEqual(snapshot.bridge_calls, 1)
        self.assertTrue(snapshot.bridge_ok)
        self.assertIs(context.scope_kind, ScriptScopeKind.ASSISTANT)
        self.assertEqual(
            emit.call_args.kwargs["written_tokens"], count_tokens(_ARGS_TEXT, None) + count_tokens(_SCRIPT_CODE, None)
        )
        self.assertEqual(emit.call_args.kwargs["read_tokens"], count_tokens(result, None))
        self.assertIs(emit.call_args.kwargs["run_ok"], True)

    def test_emits_what_the_model_wrote_and_no_output_when_the_run_raises(self):
        tool, service = self._tool(self._assistant_registry())
        service.execute_workspace_script.side_effect = RuntimeError("boom")

        with patch(f"{_TOOL}.emit_savings") as emit:
            with self.assertRaises(RuntimeError):
                tool.execute("run.py")

        emit.assert_called_once()
        self.assertEqual(emit.call_args.kwargs["read_tokens"], 0)
        self.assertIs(emit.call_args.kwargs["run_ok"], False)
        self.assertEqual(
            emit.call_args.kwargs["written_tokens"], count_tokens(_ARGS_TEXT, None) + count_tokens(_SCRIPT_CODE, None)
        )

    def test_no_record_for_a_workflow_tool_step_run(self):
        registry = ScriptToolRegistry(User(id="user-1", auth_token=None), is_tool_step=True)
        registry.fill([])
        tool, _ = self._tool(registry)

        with patch(f"{_TOOL}.emit_savings") as emit:
            tool.execute("run.py")

        emit.assert_not_called()

    def test_no_record_without_a_registry(self):
        tool, _ = self._tool(None)

        with patch(f"{_TOOL}.emit_savings") as emit:
            tool.execute("run.py")

        emit.assert_not_called()

    def test_a_broken_script_lookup_never_breaks_the_run(self):
        tool, service = self._tool(self._assistant_registry())
        service.get_file_content.side_effect = RuntimeError("gone")

        with patch(f"{_TOOL}.emit_savings") as emit:
            tool.execute("run.py")

        self.assertEqual(emit.call_args.kwargs["written_tokens"], count_tokens(_ARGS_TEXT, None))


class TestRunnerForwardsArtifactPublisher(unittest.TestCase):
    """Script exports reach the publisher only through the runner's constructor kwargs."""

    def test_exported_bytes_are_published_under_the_runner_context(self):
        publisher = MagicMock()
        publisher.publish.return_value = PublishResult(link="sandbox:/v1/files/artifacts/t1/out.csv", name="out.csv")
        ctx = PublishContext(user_id="u1", conversation_id="c1", turn_id="t1")
        runner = WorkspaceScriptRunner(
            file_repository=MagicMock(),
            user_id="u1",
            conversation_id="c1",
            artifact_publisher=publisher,
            publish_context=ctx,
        )

        line = runner._export_service().store_exported_bytes("out.csv", b"a,b")

        self.assertIs(publisher.publish.call_args.args[0], ctx)
        self.assertIn("sandbox:/v1/files/artifacts/t1/out.csv", line)
