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

import logging
import os
import re
import time
from pathlib import Path
from typing import Type, Optional, Any, List

from codemie.repository.base_file_repository import FileRepository
from langchain_core.tools import ToolException
from llm_sandbox.security import SecurityPattern, SecurityPolicy
from pydantic import BaseModel, Field

from codemie_tools.base.artifact_publishing import ArtifactPublisher, PublishContext
from codemie_tools.base.execution_timing import SandboxRunReport, report_sandbox_run
from codemie_tools.base.codemie_tool import CodeMieTool
from codemie_tools.base.file_object import FileObject
from codemie_tools.base.generated_files import GeneratedFileSource
from codemie_tools.data_management.code_executor.batch_job_runner import run_via_jobs
from codemie_tools.data_management.code_executor.run_observer import (
    RunOutcome,
    SandboxFailure,
    SandboxRunObserver,
    environment_unavailable,
)
from codemie_tools.data_management.code_executor.k8s_client_manager import cluster_connection_configured
from codemie_tools.data_management.code_executor.file_export_service import FileExportService
from codemie_tools.data_management.code_executor.user_input_env import build_user_input_env
from codemie_tools.data_management.code_executor.models import (
    CodeExecutorConfig,
    ExecutionMode,
)
from codemie_tools.data_management.code_executor.sandbox_guard import (
    build_guarded_python_script,
    extract_denial_events,
)
from codemie_tools.data_management.code_executor.security_policies import (
    check_security_policy,
    get_codemie_security_policy,
    get_restricted_module_names,
)
from codemie_tools.data_management.code_executor.security_violation import LocatedViolation, format_policy_denial
from codemie_tools.data_management.code_executor.tools_vars import (
    CODE_EXECUTOR_TOOL,
    COMMON_SANDBOX_LIBRARIES,
    COMMON_SANDBOX_SYSTEM_TOOLS,
    SAFE_STDLIB_MODULES,
)

logger = logging.getLogger(__name__)

NOT_CONFIGURED_MESSAGE = (
    "Code Executor is not configured on this deployment (it needs CODE_EXECUTOR_ENABLED=true and a "
    "Kubernetes cluster connection). Do not retry; tell the user an administrator must set it up."
)


def is_standalone() -> bool:
    return os.getenv("STANDALONE", "").strip().lower() in ("1", "true", "yes", "on", "y", "t")


def is_code_executor_enabled() -> bool:
    return os.getenv("CODE_EXECUTOR_ENABLED", "false").lower() == "true"


_DENIAL_EVENT_FIELD_LIMITS: dict[str, int] = {
    "operation": 128,
    "path": 4096,
    "reason": 128,
}
_DENIAL_EVENT_SAMPLE_PATHS = 3
MAX_STORED_FILE_PATHS = 10
MAX_STORED_FILES_TOTAL_BYTES = 100 * 1024 * 1024

_BLOCKED_EXPORT_PATH_PREFIXES: frozenset[str] = frozenset(
    {
        "/proc",
        "/etc",
        "/sys",
        "/var",
        "/root",
        "/boot",
        "/dev",
        "/run",
    }
)


def get_code_executor_input_schema(
    execution_mode: ExecutionMode,
    blocked_modules: Optional[str] = None,
    file_names: Optional[List[str]] = None,
) -> Type[BaseModel]:
    """
    Create input schema for sandboxed code execution.

    Args:
        execution_mode: Execution mode (SANDBOX)
        blocked_modules: Comma-separated string of blocked modules (for sandbox mode)
        file_names: Optional list of filenames to include in description

    Returns:
        BaseModel class with customized field descriptions
    """

    # Base code description
    code_description = f"""
        Python code to execute in an isolated environment.

        IMPORTANT CONSTRAINTS:
        - Code MUST be Python only
        - ONLY use pre-installed libraries or Python standard library modules
        - External libraries NOT in the pre-installed list are NOT available and will cause import errors
        - Code that attempts to import unavailable libraries will FAIL

        Pre-installed Python libraries: {', '.join(COMMON_SANDBOX_LIBRARIES)}

        Available system tools (can be invoked via subprocess if allowed): {', '.join(COMMON_SANDBOX_SYSTEM_TOOLS)}

        SAFE standard library modules: {SAFE_STDLIB_MODULES}

        BLOCKED modules for security: {blocked_modules}

        MATPLOTLIB PLOT GENERATION - TWO APPROACHES:

        Approach 1 (RECOMMENDED for filename control):
          plt.figure(figsize=(12, 6))
          plt.plot(x, y, label="My Data")
          plt.xlabel("X axis")
          plt.ylabel("Y axis")
          plt.title("My Plot Title")
          plt.legend()
          plt.grid(True)
          plt.savefig("my_plot.png")
          # Then specify export_files=["my_plot.png"] parameter

        Approach 2 (automatic capture):
          plt.figure(figsize=(12, 6))
          plt.plot(x, y, label="My Data")
          plt.xlabel("X axis")
          plt.ylabel("Y axis")
          plt.title("My Plot Title")
          plt.legend()
          plt.grid(True)
          plt.show()  # Auto-captured with auto-generated filename
        """.strip()

    # Add file information if provided
    if file_names:
        file_list = ", ".join([f"'{name}'" for name in file_names])
        files_info = (
            f"AVAILABLE FILES IN WORKING DIRECTORY:\n{file_list}\n"
            f"IMPORTANT: Use these EXACT filenames (including brackets, spaces, parentheses) in your code.\n\n"
        )
        code_description = f"{files_info}{code_description}"

    class CodeExecutorInput(BaseModel):
        code: str = Field(description=code_description)
        export_files: Optional[List[str]] = Field(
            default=None,
            description="List of file paths to export after code execution. Files will be stored using file_repository.",
        )
        stored_file_paths: list[str] | None = Field(
            default=None,
            description=(
                "Workspace paths of stored files, exactly as the retrieval returned them (workspace_path, shaped "
                "'attachments/<id>/<uuid>/<name>'; never build a path yourself), to make available in the working "
                "directory under their file name."
            ),
        )

    return CodeExecutorInput


class CodeExecutorTool(CodeMieTool):
    """
    Tool for executing Python code in an isolated sandbox.

    Every execution runs in its own Kubernetes Job (sandbox-jobs): one pod is started for the run,
    receives the input files, runs the guarded script and is deleted afterwards. Nothing persists
    between executions.

    Features:
    - Infinite Loop Protection: Automatic timeout after execution_timeout seconds
    - Resource-Intensive Operation Control: CPU and memory limits on the Job pod
    - Security Policy: Code validation before the Job is created
    - Concurrency: CODE_EXECUTOR_MAX_POD_POOL_SIZE caps concurrent Jobs per replica
    - File upload/export capabilities with isolation
    """

    name: str = CODE_EXECUTOR_TOOL.name
    description: str = CODE_EXECUTOR_TOOL.description
    args_schema: Type[BaseModel] = get_code_executor_input_schema(
        execution_mode=ExecutionMode.SANDBOX,
        blocked_modules=None,
        file_names=None,
    )
    config: Optional[CodeExecutorConfig] = None
    file_repository: Optional[Any] = None
    user_id: Optional[str] = ""
    input_files: Optional[List[FileObject]] = Field(default=None, exclude=True)
    artifact_publisher: ArtifactPublisher | None = Field(default=None, exclude=True)
    publish_context: PublishContext | None = Field(default=None, exclude=True)
    # Runtime-only: set by the workflow ToolNode (pass_user_input); never part of the agent-facing schema.
    user_input: str | None = Field(default=None, exclude=True)
    security_policy: SecurityPolicy = None
    # Bound per request by the platform; reads stored workspace files for `stored_file_paths`.
    generated_files: GeneratedFileSource | None = Field(default=None, exclude=True)

    def __init__(  # noqa: PLR0913 - tool dependencies injected by the toolkit
        self,
        file_repository: FileRepository,
        user_id: Optional[str] = "",
        input_files: Optional[List[FileObject]] = None,
        execution_mode: Optional[ExecutionMode] = None,
        artifact_publisher: ArtifactPublisher | None = None,
        publish_context: PublishContext | None = None,
    ):
        """
        Initialize the CodeExecutorTool.

        Configuration can be provided directly or loaded from environment variables.
        Environment variables:
        - CODE_EXECUTOR_* for various configuration options (see CodeExecutorConfig)
        - CODE_EXECUTOR_KUBECONFIG_PATH: Path to kubeconfig file (takes priority over in-cluster config)

        Execution mode precedence (highest to lowest):
        1. execution_mode parameter (if provided)
        2. CODE_EXECUTOR_EXECUTION_MODE env var (default: sandbox)

        Args:
            file_repository: Repository for storing files generated by code execution
            user_id: User ID for file ownership attribution
            input_files: Optional list of FileObject instances to upload to sandbox before execution
            execution_mode: Execution mode (ExecutionMode.SANDBOX only).
                           If provided, takes highest precedence over environment configuration.
            artifact_publisher: `ArtifactPublisher` that stores exported files
            publish_context: `PublishContext` the exported files are published under
        """
        super().__init__()
        base_config = CodeExecutorConfig.from_env()

        # Determine execution mode with precedence:
        # 1. Explicit execution_mode parameter (highest priority)
        # 2. Config from CODE_EXECUTOR_EXECUTION_MODE env var (default: sandbox)
        self._mode_override = execution_mode is not None
        if execution_mode:
            validated_execution_mode = CodeExecutorConfig.validate_execution_mode(execution_mode)
            self.config = base_config.model_copy(update={"execution_mode": validated_execution_mode})
        else:
            self.config = base_config

        self.file_repository = file_repository
        self.user_id = user_id
        self.input_files = input_files or []
        self.artifact_publisher = artifact_publisher
        self.publish_context = publish_context

        if self.input_files:
            logger.debug(f"Input files: {len(self.input_files)}")

        # Initialize security policy and blocked modules
        yaml_path = Path(self.config.yaml_policy_path) if self.config.yaml_policy_path else None
        blocked_modules_str = None

        #
        self.security_policy = get_codemie_security_policy(
            severity_threshold=self.config.security_threshold, yaml_config_path=yaml_path
        )
        blocked_modules_list = get_restricted_module_names(
            severity_threshold=self.config.security_threshold, yaml_config_path=yaml_path
        )
        blocked_modules_str = ", ".join(blocked_modules_list) if blocked_modules_list else "None (unrestricted mode)"

        # Create args_schema for sandbox mode
        file_names = [f.name for f in self.input_files] if self.input_files else None
        self.args_schema = get_code_executor_input_schema(
            execution_mode=self.config.execution_mode,
            blocked_modules=blocked_modules_str,
            file_names=file_names,
        )

    def _get_user_workdir(self) -> str:
        """
        Get user-specific working directory to ensure isolation between users.

        Uses sanitized user ID to create isolated workdir paths, preventing
        directory traversal and shell-injection attacks. The workdir is later
        interpolated unquoted into a bash wrapper script (batch_job_runner.py),
        so only a safe charset is allowed through.

        Returns:
            str: User-specific workdir path
        """
        if self.user_id:
            safe_user_id = re.sub(r"[^A-Za-z0-9_-]", "_", self.user_id)
            return f"{self.config.workdir_base}/{safe_user_id}"
        return self.config.workdir_base

    def execute(
        self, code: str, export_files: list[str] | None = None, stored_file_paths: list[str] | None = None
    ) -> str:
        """
        Execute Python code in a dedicated sandbox Job.

        Workflow:
        1. Validates code against the security policy
        2. Creates one Job, uploads input files (from constructor) and runs the code with timeout protection
        3. Processes and formats results
        4. Exports files if requested

        Args:
            code: The Python code to execute
            export_files: List of file paths to export after execution
            stored_file_paths: Workspace paths of stored files to upload by name next to the input files

        Returns:
            Execution result including stdout, stderr, and exit code.
            For sandbox mode with export_files and file_repository,
            includes URLs for exported files.

        Raises:
            ToolException: If execution fails, security validation fails,
                          the Job cannot run, or file upload fails
        """
        logger.debug(
            f"Executing code in SANDBOX mode (reason: "
            f"{'explicit parameter' if hasattr(self, '_mode_override') else 'CODE_EXECUTOR_EXECUTION_MODE env var or default'})"
        )
        sandbox_run = SandboxRunObserver()
        started = time.monotonic()
        try:
            return self._execute_sandbox(code, export_files, sandbox_run, stored_file_paths)
        except BaseException as error:  # a cancelled run is an ended run too: its outcome must say so
            sandbox_run.fail(error)
            raise
        finally:
            self._report_run(sandbox_run, time.monotonic() - started)

    def _report_run(self, sandbox_run: SandboxRunObserver, elapsed_seconds: float) -> None:
        """Hand the run's facts to whoever listens (the platform turns them into metrics)."""
        report_sandbox_run(
            SandboxRunReport(
                tool_name=self.name,
                sandbox_mode=self.config.sandbox_mode.value,
                sandbox_run=sandbox_run,
                elapsed_seconds=elapsed_seconds,
                metadata=self.metadata,
                user_id=self.user_id,
            )
        )

    def _execute_sandbox(
        self,
        code: str,
        export_files: list[str] | None = None,
        sandbox_run: SandboxRunObserver | None = None,
        stored_file_paths: list[str] | None = None,
    ) -> str:
        """
        Execute Python code in isolated Kubernetes sandbox environment.

        Args:
            code: The Python code to execute
            export_files: List of file paths to export after execution

        Returns:
            Execution result including stdout, stderr, and exit code

        Raises:
            ToolException: If execution fails
        """
        self._ensure_executor_configured()
        user_input_env = self._user_input_env()
        user_workdir = self._get_user_workdir()
        self._validate_export_paths(export_files, user_workdir)
        guarded_code = build_guarded_python_script(
            code,
            workspace_root=user_workdir,
            max_threads=self.config.max_threads,
            max_open_files=self.config.max_open_files,
            extra_env=user_input_env,
        )
        logger.info(
            f"code_execution_started: user_id={self.user_id}, sandbox_mode={self.config.sandbox_mode.value}, "
            f"workdir={user_workdir}, created_by_env={self.config.creator_env}, domain=code_executor"
        )
        try:
            self._validate_code_security_policy(code)
            return run_via_jobs(
                self.config,
                guarded_code,
                self._upload_inputs(stored_file_paths),
                export_files,
                user_workdir,
                self._format_execution_result,
                self._store_exported_bytes,
                self._log_execution_timing,
                lambda stdout, stderr: self._log_guard_denials(stdout, stderr, workdir=user_workdir),
                sandbox_run,
            )
        except ImportError as e:
            raise ToolException(
                "Required library is not installed. Please install it with: pip install llm-sandbox kubernetes"
            ) from e
        except SandboxFailure as e:
            if e.outcome == RunOutcome.SANDBOX_ERROR:
                raise SandboxFailure(environment_unavailable(str(e)), e.outcome) from e
            raise
        except ToolException:
            raise
        except Exception as e:
            # Enhanced error logging with exception type and details
            error_type = type(e).__name__
            error_msg = str(e)
            error_repr = repr(e)

            logger.error(
                f"Error executing code - Exception Type: {error_type}, Message: {error_msg}, Repr: {error_repr}",
                exc_info=True,
            )

            # Reaching here means the execution environment failed, not the user's code (code errors come
            # back as a non-zero exit code and are reported by _format_execution_result).
            detailed_error = f"{error_type}: {error_msg}" if error_msg else f"{error_type}: {error_repr}"
            raise ToolException(environment_unavailable(detailed_error)) from e

    def _user_input_env(self) -> dict[str, str] | None:
        """The USER_INPUT env of this call, or None when the workflow state did not ask for it."""
        return build_user_input_env(self.user_input)

    @staticmethod
    def _ensure_executor_configured() -> None:
        """Standalone only: fail fast, before any Kubernetes client is built, when Code Executor is not set up."""
        if not is_standalone():
            return
        from codemie.configs.customer_config import customer_config  # noqa: PLC0415

        flag = customer_config.configured_feature_enabled("dynamicCodeInterpreter")
        if not (flag and is_code_executor_enabled() and cluster_connection_configured()):
            raise ToolException(NOT_CONFIGURED_MESSAGE)

    def _validate_code_security_policy(self, code: str) -> None:
        """Validate code against the security policy before the Job is created."""
        if self.security_policy is None:
            return
        is_safe, violations = check_security_policy(self.security_policy, code)
        if not is_safe:
            error_msg = format_policy_denial(violations)
            # Log description and position only: the fragment is user code and stays out of the log.
            details = ", ".join(self._violation_log_detail(v) for v in violations[:3])
            logger.warning(
                f"code_execution_blocked: user_id={self.user_id}, reason=security_policy, "
                f"violations={len(violations)}, details={details}, "
                f"created_by_env={self.config.creator_env}, domain=code_executor"
            )
            raise SandboxFailure(error_msg, RunOutcome.POLICY_DENIED)

    @staticmethod
    def _violation_log_detail(violation: SecurityPattern) -> str:
        if isinstance(violation, LocatedViolation):
            return f"{violation.description} at {violation.line}:{violation.column}"
        return violation.description

    @staticmethod
    def _validate_export_paths(export_files: Optional[List[str]], workdir: str) -> None:
        if not export_files:
            return
        normalized_workdir = os.path.realpath(workdir)
        for path in export_files:
            if os.path.isabs(path):
                raise ToolException(f"Export path must be relative to the working directory: {path!r}")
            normalized = os.path.realpath(os.path.join(workdir, path))
            if not normalized.startswith(normalized_workdir + os.sep):
                raise ToolException(f"Export path must resolve inside the working directory: {path!r}")
            for blocked in _BLOCKED_EXPORT_PATH_PREFIXES:
                if normalized == blocked or normalized.startswith(blocked + os.sep):
                    raise ToolException(f"Export path targets a restricted system directory: {path!r}")

    @staticmethod
    def _log_execution_timing(session_time: float, exec_time: float) -> None:
        """
        Log execution timing information.

        Args:
            session_time: Time spent acquiring session
            exec_time: Time spent executing code
        """
        total_time = session_time + exec_time
        logger.debug(
            f"Total execution time: session={session_time:.2f}s, exec={exec_time:.2f}s, total={total_time:.2f}s"
        )

    def _format_execution_result(self, result: Any) -> str:
        """
        Format execution result into a human-readable string.

        Filters out internal setup messages from stdout to provide cleaner output.

        Args:
            result: Execution result object with stdout, stderr, and exit_code

        Returns:
            str: Formatted result string

        Raises:
            ToolException: If execution failed (non-zero exit code)
        """
        output_parts = []

        # Filter stdout to remove internal setup messages
        if result.stdout:
            filtered_stdout = self._filter_stdout(result.stdout)
            if filtered_stdout:
                output_parts.append(f"{filtered_stdout}")

        if result.stderr:
            filtered_stderr = self._filter_guard_markers(result.stderr)
            if filtered_stderr:
                output_parts.append(f"STDERR:\n{filtered_stderr}")

        if result.exit_code != 0:
            logger.warning(f"Code execution failed with exit code {result.exit_code}")
            raise ToolException(f"Code execution failed.\n\n{chr(10).join(output_parts)}")

        return chr(10).join(output_parts) if output_parts else "Code executed successfully with no output."

    def _log_guard_denials(self, stdout: str, stderr: str, *, workdir: str) -> None:
        # Guard markers are always written to stderr by the sandbox wrapper; stdout carries no denial events.
        # Execution has already finished by this point, so all denials for this run are collected up front;
        # grouping them here trades one log line per denied path for one line per (operation, reason) pair.
        del stdout
        grouped: dict[tuple[str, str], list[str]] = {}
        for event in extract_denial_events(stderr):
            if set(event) != set(_DENIAL_EVENT_FIELD_LIMITS):
                logger.debug(
                    "Skipping malformed denial event (unexpected fields %s): %r",
                    set(event).symmetric_difference(_DENIAL_EVENT_FIELD_LIMITS),
                    event,
                )
                continue
            if any(
                not isinstance(event[field], str) or not event[field] or len(event[field]) > max_length
                for field, max_length in _DENIAL_EVENT_FIELD_LIMITS.items()
            ):
                logger.debug("Skipping denial event with invalid field values: %r", event)
                continue
            grouped.setdefault((event["operation"], event["reason"]), []).append(event["path"])

        for (operation, reason), paths in grouped.items():
            sample_paths = paths[:_DENIAL_EVENT_SAMPLE_PATHS]
            extra = len(paths) - len(sample_paths)
            sample = ", ".join(sample_paths) + (f", +{extra} more" if extra else "")
            logger.info(
                "filesystem_access_denied: sandbox_mode=%s user_id=%s workdir=%s "
                "operation=%s reason=%s count=%d paths=[%s] created_by_env=%s domain=code_executor",
                self.config.sandbox_mode.value,
                self.user_id,
                workdir,
                operation,
                reason,
                len(paths),
                sample,
                self.config.creator_env,
            )

    @staticmethod
    def _filter_stdout(stdout: str) -> str:
        """
        Filter out internal setup messages from stdout.

        Args:
            stdout: Raw stdout output

        Returns:
            str: Filtered stdout with internal messages removed
        """
        # Filter out setup/initialization messages
        lines = stdout.split("\n")
        filtered_lines = [line for line in lines if "Python plot detection setup complete" not in line]
        return "\n".join(filtered_lines).strip()

    @staticmethod
    def _filter_guard_markers(text: str) -> str:
        return "\n".join(line for line in text.splitlines() if not line.startswith("__CODEMIE_FS_DENIED__")).strip()

    def _export_service(self) -> FileExportService:
        return FileExportService(self.user_id, self.artifact_publisher, self.publish_context)

    def _read_input_file_bytes(self, file_objects: Optional[List[FileObject]]) -> dict[str, bytes]:
        """Read input FileObject bytes from the repository for sandbox-jobs upload."""
        if not file_objects:
            return {}
        if not self.file_repository:
            raise ToolException("Cannot upload files: file_repository not available")
        out: dict[str, bytes] = {}
        for fo in file_objects:
            relative_path = Path(fo.name)
            if relative_path.is_absolute() or ".." in relative_path.parts:
                raise ToolException(f"Invalid file path for sandbox upload: {fo.name}")
            # A file that already carries its content is not re-read: its name is the sandbox path, which is not
            # always the name of the stored blob (workspace files that reference a skill's stored file).
            content = fo.bytes_content()
            if content is None:
                content = self.file_repository.read_file(
                    file_name=fo.name,
                    owner=fo.owner,
                    mime_type=fo.mime_type,
                ).bytes_content()
            out[relative_path.as_posix()] = content
        return out

    def _upload_inputs(self, stored_file_paths: list[str] | None) -> dict[str, bytes]:
        """Every file the run uploads: request inputs plus the stored workspace files, by file name."""
        inputs = self._read_input_file_bytes(self.input_files)
        for name, content in self._resolve_stored_inputs(stored_file_paths):
            if name in inputs:
                raise ToolException(
                    f"Cannot upload stored file '{name}': a file with this name is already provided to the sandbox. "
                    "Rename one of the files."
                )
            inputs[name] = content
        return inputs

    def _resolve_stored_inputs(self, paths: list[str] | None) -> list[tuple[str, bytes]]:
        """Resolve stored workspace paths to (file name, bytes) through the bound reader; names must be unique."""
        if not paths:
            return []
        if self.generated_files is None:
            raise ToolException(
                "stored_file_paths cannot be used: no stored files are available in this run "
                "(they need a conversation)."
            )
        if len(paths) > MAX_STORED_FILE_PATHS:
            raise ToolException(f"At most {MAX_STORED_FILE_PATHS} stored files can be passed in one call.")
        resolved: list[tuple[str, bytes]] = []
        seen: set[str] = set()
        total = 0
        for path in paths:
            name, content = self.generated_files.read_stored(path)
            total += len(content)
            if total > MAX_STORED_FILES_TOTAL_BYTES:
                raise ToolException("The stored files are too large to upload to the sandbox in one call.")
            if name in seen:
                raise ToolException(
                    f"Two stored files have the name '{name}'; the sandbox keeps one file per name. "
                    "Pass only one of them."
                )
            seen.add(name)
            resolved.append((name, content))
        return resolved

    def _store_exported_bytes(self, exported: dict[str, bytes]) -> List[str]:
        """Persist already-pulled file bytes via FileExportService, return sandbox URLs."""
        if not exported:
            return []
        export_service = self._export_service()
        urls: List[str] = []
        for rel_path, content in exported.items():
            url = export_service.store_exported_bytes(rel_path, content)
            if url:
                urls.append(url)
        if urls:
            logger.info(
                f"files_exported: user_id={self.user_id}, paths={urls}, "
                f"created_by_env={self.config.creator_env}, domain=code_executor"
            )
        return urls
