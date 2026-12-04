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

import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException

from codemie_tools.base.file_object import FileObject
from codemie_tools.data_management.code_executor.code_executor_tool import CodeExecutorTool
from codemie_tools.data_management.code_executor.models import SandboxMode


class TestCodeExecutorToolFileUpload(unittest.TestCase):
    """Test suite for optimized file upload logic."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_file_repo = MagicMock()
        self.mock_session = MagicMock()
        self.tool = CodeExecutorTool(file_repository=self.mock_file_repo, user_id="test_user")

    def test_upload_files_single_call(self):
        """Test that files are uploaded with individual file calls."""
        # Create mock file objects
        file1 = FileObject(name="file1.txt", mime_type="text/plain", owner="test_user")
        file2 = FileObject(name="file2.csv", mime_type="text/csv", owner="test_user")

        # Mock file repository reads
        mock_content1 = MagicMock()
        mock_content1.bytes_content.return_value = b"content1"
        mock_content2 = MagicMock()
        mock_content2.bytes_content.return_value = b"content2"

        self.mock_file_repo.read_file.side_effect = [mock_content1, mock_content2]

        # Call upload
        self.tool._upload_files_to_sandbox(
            session=self.mock_session, file_objects=[file1, file2], workdir="/test/workdir"
        )

        # Verify copy_to_runtime was called for each file
        assert self.mock_session.copy_to_runtime.call_count == 2

        # Verify the calls were made with individual file paths
        calls = self.mock_session.copy_to_runtime.call_args_list
        # Extract source paths from calls
        source_paths = [call[0][0] for call in calls]
        # Verify source paths end with the file names
        assert any(path.endswith("file1.txt") for path in source_paths)
        assert any(path.endswith("file2.csv") for path in source_paths)

        # Verify destinations are correct
        dest_paths = [call[0][1] for call in calls]
        assert all(path == "/test/workdir/file1.txt" or path == "/test/workdir/file2.csv" for path in dest_paths)

    def test_upload_files_repository_reads(self):
        """Test that all files are read from repository."""
        file1 = FileObject(name="file1.txt", mime_type="text/plain", owner="test_user")
        file2 = FileObject(name="file2.txt", mime_type="text/plain", owner="test_user")

        mock_content = MagicMock()
        mock_content.bytes_content.return_value = b"content"
        self.mock_file_repo.read_file.return_value = mock_content

        self.tool._upload_files_to_sandbox(
            session=self.mock_session, file_objects=[file1, file2], workdir="/test/workdir"
        )

        # Verify all files were read from repository
        assert self.mock_file_repo.read_file.call_count == 2

        # Verify read_file was called with correct parameters
        calls = self.mock_file_repo.read_file.call_args_list
        assert calls[0][1]['file_name'] == 'file1.txt'
        assert calls[1][1]['file_name'] == 'file2.txt'

    def test_upload_files_temp_directory_cleanup(self):
        """Test that temporary directory is cleaned up."""
        file1 = FileObject(name="file1.txt", mime_type="text/plain", owner="test_user")

        mock_content = MagicMock()
        mock_content.bytes_content.return_value = b"content"
        self.mock_file_repo.read_file.return_value = mock_content

        # Track temp directory
        temp_dirs = []

        original_tempdir = tempfile.TemporaryDirectory

        class MockTempDir:
            def __init__(self, *args, **kwargs):
                self.temp_dir = original_tempdir(*args, **kwargs)
                temp_dirs.append(self.temp_dir)

            def __enter__(self):
                return self.temp_dir.__enter__()

            def __exit__(self, *args):
                return self.temp_dir.__exit__(*args)

        with patch('tempfile.TemporaryDirectory', MockTempDir):
            self.tool._upload_files_to_sandbox(session=self.mock_session, file_objects=[file1], workdir="/test/workdir")

            # Verify temp directory was created and cleaned up
            assert len(temp_dirs) == 1


class TestCodeExecutorToolPodDiscovery(unittest.TestCase):
    """Test suite for pod discovery logic."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_file_repo = MagicMock()
        self.tool = CodeExecutorTool(user_id="test_user", file_repository=self.mock_file_repo)

    @patch('codemie_tools.data_management.code_executor.code_executor_tool.SandboxSessionManager')
    def test_get_available_pod_name_success(self, mock_manager_class):
        """Test that deprecated _get_available_pod_name always returns None."""
        mock_manager = MagicMock()
        mock_manager_class.return_value = mock_manager

        # The method is deprecated and always returns None
        pod_name = self.tool._get_available_pod_name()

        # Deprecated method should always return None
        assert pod_name is None, "Deprecated method should always return None"

    @patch('codemie_tools.data_management.code_executor.code_executor_tool.SandboxSessionManager')
    def test_get_available_pod_name_returns_none_for_new_pod(self, mock_manager_class):
        """Test that None is returned for new pod creation without raising exception."""
        mock_manager = MagicMock()
        mock_manager._get_available_pod_name.return_value = None
        mock_manager_class.return_value = mock_manager

        # Should NOT raise exception when None is returned (normal case for new pod creation)
        pod_name = self.tool._get_available_pod_name()

        # None is valid - means create new pod
        assert pod_name is None, "Should return None for new pod creation"

    @patch('codemie_tools.data_management.code_executor.code_executor_tool.SandboxSessionManager')
    def test_get_available_pod_name_uses_config(self, mock_manager_class):
        """Test that deprecated method doesn't use session manager."""
        mock_manager = MagicMock()
        mock_manager_class.return_value = mock_manager

        result = self.tool._get_available_pod_name()

        # Deprecated method should return None without using session manager
        assert result is None, "Deprecated method should return None"
        # Session manager should not be called since method is deprecated
        mock_manager_class.assert_not_called()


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

    def setUp(self) -> None:
        self.mock_file_repo = MagicMock()

    @patch('codemie_tools.data_management.code_executor.code_executor_tool.SandboxSessionManager')
    def test_execute_with_file_upload(self, mock_manager_class):
        """Test execute workflow with file upload."""
        # Setup
        mock_manager = MagicMock()
        mock_session = MagicMock()
        mock_manager.get_session.return_value = mock_session
        mock_manager_class.return_value = mock_manager

        # Mock session behavior
        mock_session.is_safe.return_value = (True, [])
        mock_result = MagicMock()
        mock_result.stdout = "Success"
        mock_result.stderr = ""
        mock_result.exit_code = 0
        mock_session.run.return_value = mock_result

        # Create tool with input files
        file1 = FileObject(name="input.csv", mime_type="text/csv", owner="user")
        mock_file_repo = MagicMock()
        mock_content = MagicMock()
        mock_content.bytes_content.return_value = b"data"
        mock_file_repo.read_file.return_value = mock_content

        from codemie_tools.data_management.code_executor.models import ExecutionMode, SandboxMode

        tool = CodeExecutorTool(
            file_repository=mock_file_repo, user_id="user", input_files=[file1], execution_mode=ExecutionMode.SANDBOX
        )
        tool.config = tool.config.model_copy(update={"sandbox_mode": SandboxMode.SHARED})

        # Patch _get_available_pod_name to return a pod name
        with patch.object(tool, '_get_available_pod_name', return_value="test-pod"):
            result = tool.execute(code="print('test')", export_files=None)

            # Verify file was uploaded (copy_to_runtime called)
            assert mock_session.copy_to_runtime.called
            # Verify code was executed
            mock_session.run.assert_called_once()
            # Verify result
            assert "Success" in result


class TestCodeExecutorToolPodManifest(unittest.TestCase):
    """Tests for _create_default_pod_manifest security hardening."""

    def setUp(self) -> None:
        self.mock_file_repo = MagicMock()

    def _build_tool(self) -> CodeExecutorTool:
        from codemie_tools.data_management.code_executor.models import ExecutionMode

        return CodeExecutorTool(
            file_repository=self.mock_file_repo,
            user_id="user",
            execution_mode=ExecutionMode.SANDBOX,
        )

    def test_pod_manifest_sets_readonly_root_filesystem_and_default_seccomp(self) -> None:
        tool = self._build_tool()
        manifest = tool._create_default_pod_manifest("test-pod")

        container = manifest["spec"]["containers"][0]
        container_sec = container["securityContext"]
        assert container_sec["readOnlyRootFilesystem"] is True
        assert container_sec["seccompProfile"] == {"type": "RuntimeDefault"}

        pod_sec = manifest["spec"]["securityContext"]
        assert pod_sec["seccompProfile"] == {"type": "RuntimeDefault"}

    def test_pod_manifest_keeps_existing_writable_mounts(self) -> None:
        tool = self._build_tool()
        manifest = tool._create_default_pod_manifest("test-pod")

        mounts = manifest["spec"]["containers"][0]["volumeMounts"]
        mount_paths = {m["mountPath"] for m in mounts}
        assert "/tmp/runtime" in mount_paths
        assert "/home/codemie" in mount_paths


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
        tool.config = tool.config.model_copy(update={"sandbox_mode": SandboxMode.SHARED})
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
    """The env travels in the guarded script of that call only; session.run keeps its signature."""

    @staticmethod
    def _run(user_input):
        tool = TestUserInputEnv._tool(user_input)
        session = MagicMock()
        session.is_safe.return_value = (True, [])
        session.run.return_value = MagicMock(stdout="ok", stderr="", exit_code=0)
        with (
            patch.object(CodeExecutorTool, "_acquire_session", return_value=(session, 0.0)),
            patch.object(CodeExecutorTool, "_get_user_workdir", return_value="/home/codemie/u"),
            patch.object(CodeExecutorTool, "_ensure_executor_configured"),
            patch.object(CodeExecutorTool, "_log_guard_denials"),
        ):
            tool._execute_sandbox("print(1)")
        return session.run

    def test_flagged_call_script_carries_user_input(self):
        run = self._run("hello world")
        script = run.call_args[0][0]
        assert "'USER_INPUT': 'hello world'" in script
        assert set(run.call_args[1]) == {"timeout"}

    def test_unflagged_call_script_has_no_user_input(self):
        script = self._run(None).call_args[0][0]
        assert "USER_INPUT" not in script
