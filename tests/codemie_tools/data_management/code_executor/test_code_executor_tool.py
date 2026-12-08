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

"""Tests for CodeExecutorTool optimizations."""

import unittest
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie_tools.base.file_object import FileObject
from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
from codemie_tools.data_management.code_executor.models import SandboxMode


class TestCodeExecutorToolUserWorkdir(unittest.TestCase):
    """Test suite for user workdir isolation."""

    def setUp(self) -> None:
        self.mock_file_repo = MagicMock()

    def test_get_user_workdir_with_user_id(self):
        """Test workdir generation with user ID."""
        tool = CodeExecutorTool(user_id="user123", file_repository=self.mock_file_repo)
        workdir = tool._get_user_workdir()

        assert workdir == f"{tool.config.workdir_base}/user123"

    def test_get_user_workdir_without_user_id(self):
        """Test workdir generation without user ID."""
        tool = CodeExecutorTool(user_id="", file_repository=self.mock_file_repo)
        workdir = tool._get_user_workdir()

        assert workdir == tool.config.workdir_base

    def test_get_user_workdir_sanitizes_path(self):
        """Test that workdir sanitizes dangerous characters."""
        tool = CodeExecutorTool(user_id="user/../admin", file_repository=self.mock_file_repo)
        workdir = tool._get_user_workdir()

        assert "/.." not in workdir
        assert workdir == f"{tool.config.workdir_base}/user____admin"

    def test_get_user_workdir_sanitizes_backslash(self):
        """Test that workdir sanitizes backslashes."""
        tool = CodeExecutorTool(user_id="user\\admin", file_repository=self.mock_file_repo)
        workdir = tool._get_user_workdir()

        assert "\\" not in workdir
        assert workdir == f"{tool.config.workdir_base}/user_admin"

    def test_get_user_workdir_sanitizes_shell_metacharacters(self):
        """Test that workdir strips shell metacharacters that could inject commands
        into the unquoted bash wrapper script built by batch_job_runner.py."""
        tool = CodeExecutorTool(user_id="user; rm -rf / #", file_repository=self.mock_file_repo)
        workdir = tool._get_user_workdir()

        for char in (";", " ", "`", "$", "|", "&", "(", ")", "#", "'", '"'):
            assert char not in workdir
        assert workdir == f"{tool.config.workdir_base}/user__rm_-rf____"


class TestCodeExecutorToolIntegration(unittest.TestCase):
    """Integration tests for CodeExecutorTool."""

    def test_execute_with_file_upload(self):
        """Input files reach the Job runner as bytes and the run result is returned."""
        from codemie_tools.data_management.code_executor.models import ExecutionMode

        file1 = FileObject(name="input.csv", mime_type="text/csv", owner="user")
        mock_file_repo = MagicMock()
        mock_content = MagicMock()
        mock_content.bytes_content.return_value = b"data"
        mock_file_repo.read_file.return_value = mock_content

        tool = CodeExecutorTool(
            file_repository=mock_file_repo, user_id="user", input_files=[file1], execution_mode=ExecutionMode.SANDBOX
        )
        tool.config = tool.config.model_copy(update={"sandbox_mode": SandboxMode.JOBS})
        fake_result = MagicMock(stdout="Success", stderr="", exit_code=0, exported_files={})

        with patch("codemie_tools.data_management.code_executor.batch_job_runner.BatchJobRunner") as runner_cls:
            runner_cls.return_value.run.return_value = fake_result
            result = tool.execute(code="print('test')", export_files=None)

        assert runner_cls.return_value.run.call_args.kwargs["input_files"] == {"input.csv": b"data"}
        runner_cls.return_value.run.assert_called_once()
        assert "Success" in result


if __name__ == '__main__':
    pytest.main([__file__, '-v'])


def test_exported_bytes_go_through_the_injected_publisher_and_context():
    """The tool hands its publisher and context to the export service (nothing in the chain is mocked)."""
    from codemie_tools.base.artifact_publishing import PublishContext, PublishResult

    publisher = MagicMock()
    publisher.publish.return_value = PublishResult(link="sandbox:/v1/files/abc", name="out.csv")
    context = PublishContext(user_id="u1", conversation_id="c1", turn_id="t1")
    tool = CodeExecutorTool(
        file_repository=MagicMock(), user_id="u1", artifact_publisher=publisher, publish_context=context
    )

    lines = tool._store_exported_bytes({"out.csv": b"a,b\n"})

    assert lines == [" File 'out.csv', URL `sandbox:/v1/files/abc`"]
    assert publisher.publish.call_args.args[0] is context


class TestUserInputPolicyPin:
    """The documented USER_INPUT access forms pass the default policy; subscript access stays blocked."""

    @staticmethod
    def _check(code: str):
        from codemie_tools.data_management.code_executor.security_policies import check_security_policy

        tool = CodeExecutorTool(file_repository=MagicMock(), user_id="u")
        return check_security_policy(tool.security_policy, code)

    def test_environ_get_is_allowed(self):
        is_safe, violations = self._check('import os\nprint(os.environ.get("USER_INPUT"))')
        assert is_safe, violations

    def test_getenv_is_allowed(self):
        is_safe, violations = self._check('import os\nprint(os.getenv("USER_INPUT", ""))')
        assert is_safe, violations

    def test_environ_subscript_stays_blocked(self):
        is_safe, _ = self._check('import os\nprint(os.environ["USER_INPUT"])')
        assert not is_safe


class TestUserInputEnv:
    """Sanitizing and bounding of the runtime-only user_input."""

    SENTINEL = "SECRET-PROMPT-SENTINEL"

    @staticmethod
    def _tool(user_input=None):
        tool = CodeExecutorTool(file_repository=MagicMock(), user_id="u")
        tool.user_input = user_input
        return tool

    def test_none_means_no_env(self):
        assert self._tool(None)._user_input_env() is None

    def test_strips_null_bytes_and_surrogates(self):
        env = self._tool("a\x00b\ud800c\udfffd")._user_input_env()
        assert env == {"USER_INPUT": "abcd"}

    def test_empty_string(self):
        assert self._tool("")._user_input_env() == {"USER_INPUT": ""}

    def test_non_string_is_coerced(self):
        assert self._tool(42)._user_input_env() == {"USER_INPUT": "42"}

    def test_exact_limit_passes_and_over_limit_fails(self):
        assert self._tool("a" * 32768)._user_input_env() is not None
        with pytest.raises(ToolException) as exc:
            self._tool("a" * 32769)._user_input_env()
        assert "32768" in str(exc.value) and "32769" in str(exc.value)

    def test_limit_counts_utf8_bytes(self):
        with pytest.raises(ToolException):
            self._tool("é" * 16385)._user_input_env()

    def test_sanitize_happens_before_size_check(self):
        env = self._tool("a" * 32768 + "\x00" * 10)._user_input_env()
        assert len(env["USER_INPUT"]) == 32768

    def test_error_never_contains_value(self):
        with pytest.raises(ToolException) as exc:
            self._tool(self.SENTINEL * 3000)._user_input_env()
        assert self.SENTINEL not in str(exc.value)

    def test_user_input_not_in_agent_schema(self):
        tool = self._tool(None)
        assert "user_input" not in tool.args_schema.model_fields
        assert "user_input" not in tool.model_dump()


class TestUserInputDelivery:
    """The env travels in the guarded script of that call only."""

    @staticmethod
    def _guarded_script(user_input):
        tool = TestUserInputEnv._tool(user_input)
        with (
            patch(
                "codemie_tools.data_management.code_executor.code_executor_tool.run_via_jobs", return_value="ok"
            ) as jobs,
            patch.object(CodeExecutorTool, "_get_user_workdir", return_value="/home/codemie/u"),
            patch.object(CodeExecutorTool, "_ensure_executor_configured"),
        ):
            tool._execute_sandbox("print(1)")
        return jobs.call_args[0][1]

    def test_flagged_call_script_carries_user_input(self):
        assert "'USER_INPUT': 'hello world'" in self._guarded_script("hello world")

    def test_unflagged_call_script_has_no_user_input(self):
        assert "USER_INPUT" not in self._guarded_script(None)
