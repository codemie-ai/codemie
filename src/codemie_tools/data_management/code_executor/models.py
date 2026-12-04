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

"""
Configuration models for Code Executor tool.

This module defines the configuration schema for executing Python code
in a secure, isolated Kubernetes environment.
"""

import json
import os
from enum import Enum
from typing import Optional

from llm_sandbox.security import SecurityIssueSeverity
from pydantic import Field, field_validator

from codemie.configs.logger import logger
from codemie_tools.base.models import CodeMieToolConfig
from codemie_tools.data_management.code_executor.annotations import parse_json_or_native, validate_annotation_key


class ExecutionMode(str, Enum):
    """Execution mode for code execution."""

    SANDBOX = "sandbox"


class SandboxMode(str, Enum):
    """Sandbox execution mode for code execution."""

    SHARED = "sandbox-shared"
    JOBS = "sandbox-jobs"


class CodeExecutorConfig(CodeMieToolConfig):
    """Configuration for Code Executor tool."""

    # Working directory configuration
    workdir_base: str = Field(
        default="/home/codemie",
        description="Base working directory for code execution",
    )

    # Kubernetes configuration
    namespace: str = Field(
        default="codemie-code-executor",
        description="Kubernetes namespace for executor pods",
    )

    runtime_class_name: str | None = Field(
        default="gvisor",
        description="Kubernetes runtimeClassName for executor pods. "
        "Set to 'none' or empty to omit runtimeClassName from the Job manifest and use the cluster default. "
        "Security risk: omitting runtimeClassName disables sandbox isolation (e.g. gVisor); "
        "use only in environments where the cluster default runtime provides equivalent isolation guarantees.",
    )

    tolerations: list[dict] | None = Field(
        default=None,
        description="Kubernetes tolerations applied to executor Job pods, allowing scheduling onto tainted nodes "
        "(e.g. a dedicated node pool). Accepts a list of toleration dicts "
        "({key, operator, value, effect}) or an equivalent JSON string. "
        "Leave unset to omit tolerations from the Job manifest.",
    )

    pod_annotations: dict[str, str] | None = Field(
        default=None,
        description="Kubernetes annotations applied to the executor Job pod template (sandbox-jobs mode only). "
        "Accepts a dict of string keys and string values or an equivalent JSON string. "
        "Leave unset to omit annotations from the Job manifest.",
    )

    docker_image: str = Field(
        default="codemie/codemie-code-executor:2.58.0",
        description="Docker image for Python execution environment",
    )

    # Timeout configuration (in seconds)
    execution_timeout: float = Field(
        default=30.0,
        description="Code execution timeout in seconds (protects against infinite loops)",
        gt=0,
    )

    session_timeout: float = Field(
        default=300.0,
        description="Session lifetime in seconds",
        gt=0,
    )

    default_timeout: float = Field(
        default=30.0,
        description="Default operation timeout in seconds",
        gt=0,
    )

    # Resource limits
    memory_limit: str = Field(
        default="256Mi",
        description="Memory limit for executor pods",
    )

    memory_request: str = Field(
        default="256Mi",
        description="Memory request for executor pods",
    )

    cpu_limit: str = Field(
        default="1",
        description="CPU limit for executor pods",
    )

    cpu_request: str = Field(
        default="500m",
        description="CPU request for executor pods",
    )

    ephemeral_storage_limit: str = Field(
        default="1Gi",
        description="Ephemeral storage limit for executor pods",
    )

    ephemeral_storage_request: str = Field(
        default="1Gi",
        description="Ephemeral storage request for executor pods",
    )

    # Per-execution in-process resource limits (enforced via setrlimit in the sandbox prelude)
    max_threads: int = Field(
        default=64,
        description="Maximum number of threads allowed per execution, enforced inside the sandbox process (both modes).",
        gt=0,
    )

    max_open_files: int = Field(
        default=256,
        description="Maximum number of open files allowed per execution, enforced inside the sandbox process (both modes). "
        "The Python runtime itself opens roughly 20 files before user code runs.",
        gt=0,
    )

    creator_env: str = Field(
        default="codemie",
        description="Environment identifier of the backend instance that created this executor pod/Job (from ENV env var)",
    )

    # Dynamic pod pool configuration
    max_pod_pool_size: int = Field(
        default=5,
        description="Maximum number of pods to create dynamically in the pool",
        gt=0,
    )

    pod_name_prefix: str = Field(
        default="codemie-executor-",
        description="Prefix for dynamically created pod names",
    )

    # Security configuration
    run_as_user: int = Field(
        default=1001,
        description="User ID for pod execution",
        gt=0,
    )

    run_as_group: int = Field(
        default=1001,
        description="Group ID for pod execution",
        gt=0,
    )

    fs_group: int = Field(
        default=1001,
        description="Filesystem group ID for pod execution",
        gt=0,
    )

    security_threshold: SecurityIssueSeverity = Field(
        default=SecurityIssueSeverity.HIGH,
        description="How strict security policy enforcement should be. "
        "Required; must be one of NONE, LOW, MEDIUM, HIGH. "
        "A higher threshold blocks more. Defaults to HIGH (strict). "
        "NONE: disables this severity-based policy threshold; the regex/module layer blocks nothing. "
        "LOW: permissive, blocks HIGH severity patterns only. "
        "MEDIUM: moderate, blocks MEDIUM and HIGH severity patterns. "
        "HIGH: strict, blocks LOW, MEDIUM and HIGH severity patterns. "
        "Separately from this threshold (including at NONE), the AST layer's hardcoded "
        "sandbox-escape detections (exec, eval, __import__, __builtins__) are always on — "
        "but only on the check_security_policy path (SandboxMode.JOBS); the default "
        "SandboxMode.SHARED path validates via the sandbox session's own is_safe() check "
        "and does not invoke the AST layer.",
    )

    yaml_policy_path: str = Field(
        default="",
        description="Path to custom YAML security policy file. "
        "Leave empty to use default_security_policies.yaml. "
        "If provided, file must exist or error will be raised.",
    )

    execution_mode: ExecutionMode = Field(
        default=ExecutionMode.SANDBOX,
        description="Execution mode: 'sandbox' for isolated Kubernetes pod execution. "
        "Sandbox is the only supported execution mode.",
    )

    sandbox_mode: SandboxMode = Field(
        default=SandboxMode.JOBS,
        description="Sandbox execution mode: 'sandbox-shared' (pooled long-lived pods), "
        "or 'sandbox-jobs' (one K8s Job per execution, default).",
    )

    verbose: bool = Field(
        default=False,
        description="Enable verbose logging",
    )

    keep_template: bool = Field(
        default=True,
        description="Persist template after code execution",
    )

    skip_environment_setup: bool = Field(
        default=False,
        description="Skip environment setup in sandbox",
    )

    kubeconfig_path: str = Field(
        default="",
        description="Path to kubeconfig file for Kubernetes authentication (optional)",
    )

    @field_validator("execution_mode", mode="before")
    @classmethod
    def validate_execution_mode(cls, v) -> ExecutionMode:
        """Validate execution mode value."""
        if not v:
            return ExecutionMode.SANDBOX

        # If already an enum, return it
        if isinstance(v, ExecutionMode):
            return v

        # If string, convert to enum
        if isinstance(v, str):
            v_lower = v.lower()
            if v_lower == "sandbox":
                return ExecutionMode.SANDBOX
            else:
                raise ValueError(f"Invalid execution_mode: {v}. Only 'sandbox' is supported")

        raise ValueError(f"Invalid execution_mode type: {type(v)}")

    @field_validator("sandbox_mode", mode="before")
    @classmethod
    def validate_sandbox_mode(cls, v) -> "SandboxMode":
        """Validate sandbox mode value."""
        if not v:
            return SandboxMode.JOBS

        if isinstance(v, SandboxMode):
            return v

        if isinstance(v, str):
            v_lower = v.lower()
            if v_lower == "sandbox-shared":
                return SandboxMode.SHARED
            elif v_lower == "sandbox-jobs":
                return SandboxMode.JOBS
            else:
                raise ValueError(f"Invalid sandbox_mode: {v}. Must be 'sandbox-shared' or 'sandbox-jobs'")

        raise ValueError(f"Invalid sandbox_mode type: {type(v)}")

    @field_validator("runtime_class_name", mode="before")
    @classmethod
    def validate_runtime_class_name(cls, v) -> str | None:
        if v is None:
            return None
        if isinstance(v, str) and (v.strip().lower() == "none" or v.strip() == ""):
            return None
        return v

    @field_validator("tolerations", mode="before")
    @classmethod
    def validate_tolerations(cls, v) -> list[dict] | None:
        if v is None:
            return None
        if isinstance(v, str):
            if v.strip() == "":
                return None
            try:
                v = json.loads(v)
            except json.JSONDecodeError as e:
                raise ValueError(f"Invalid tolerations JSON: {e}") from e
        if not isinstance(v, list):
            raise ValueError(f"Invalid tolerations type: {type(v)}. Must be a list of toleration dicts")
        if not v:
            return None
        return v

    @field_validator("pod_annotations", mode="before")
    @classmethod
    def validate_pod_annotations(cls, v) -> dict[str, str] | None:
        v = parse_json_or_native(v, "pod_annotations")
        if v is None:
            return None
        if not isinstance(v, dict):
            raise ValueError(f"Invalid pod_annotations type: {type(v)}. Must be a JSON object of string values")
        for key, value in v.items():
            validate_annotation_key(key)
            if not isinstance(value, str):
                raise ValueError(f"Invalid pod_annotations value for key {key!r}: must be a string, got {type(value)}")
        return v

    @field_validator("security_threshold", mode="before")
    @classmethod
    def validate_security_threshold(cls, v) -> Optional[SecurityIssueSeverity]:
        """Validate and convert security threshold value."""
        if v is None or (isinstance(v, str) and v == ""):
            raise ValueError("Invalid security_threshold: value must be one of NONE, LOW, MEDIUM, HIGH")

        # If already an enum, return it
        if isinstance(v, SecurityIssueSeverity):
            return v

        # If string, convert to enum
        if isinstance(v, str):
            threshold_map = {
                "NONE": SecurityIssueSeverity.SAFE,  # primary name
                "SAFE": SecurityIssueSeverity.SAFE,  # deprecated alias for backwards compatibility
                "LOW": SecurityIssueSeverity.LOW,
                "MEDIUM": SecurityIssueSeverity.MEDIUM,
                "HIGH": SecurityIssueSeverity.HIGH,
            }
            v_upper = v.upper()
            if v_upper not in threshold_map:
                raise ValueError(f"Invalid security_threshold: {v}. Must be one of: NONE, LOW, MEDIUM, HIGH")
            return threshold_map[v_upper]

        # If integer, convert to enum
        if isinstance(v, int):
            try:
                return SecurityIssueSeverity(v)
            except ValueError:
                raise ValueError(f"Invalid security_threshold: {v}. Must be 0 (NONE), 1 (LOW), 2 (MEDIUM), or 3 (HIGH)")

        raise ValueError(f"Invalid security_threshold type: {type(v)}")

    @classmethod
    def from_env(cls) -> "CodeExecutorConfig":
        """
        Create configuration from environment variables with fallback to defaults.

        Environment Variables:
            CODE_EXECUTOR_EXECUTION_MODE: Execution mode (sandbox only, default: sandbox)
            CODE_EXECUTOR_KUBECONFIG_PATH: Path to kubeconfig file (optional, takes priority over ENV)
            CODE_EXECUTOR_WORKDIR_BASE: Base working directory
            CODE_EXECUTOR_NAMESPACE: Kubernetes namespace
            CODE_EXECUTOR_RUNTIME_CLASS_NAME: Kubernetes runtimeClassName (default: gvisor)
            CODE_EXECUTOR_TOLERATIONS: Kubernetes tolerations for executor pods, as a JSON list of
                toleration dicts (optional, default: none)
            CODE_EXECUTOR_POD_ANNOTATIONS: Kubernetes annotations for executor Job pods, as a JSON object
                of string keys and values (optional, default: none, sandbox-jobs mode only)
            CODE_EXECUTOR_DOCKER_IMAGE: Docker image
            CODE_EXECUTOR_EXECUTION_TIMEOUT: Execution timeout in seconds
            CODE_EXECUTOR_SESSION_TIMEOUT: Session timeout in seconds
            CODE_EXECUTOR_DEFAULT_TIMEOUT: Default timeout in seconds
            CODE_EXECUTOR_MEMORY_LIMIT: Memory limit
            CODE_EXECUTOR_MEMORY_REQUEST: Memory request
            CODE_EXECUTOR_CPU_LIMIT: CPU limit
            CODE_EXECUTOR_CPU_REQUEST: CPU request
            CODE_EXECUTOR_EPHEMERAL_STORAGE_LIMIT: Ephemeral storage limit (default: 1Gi)
            CODE_EXECUTOR_EPHEMERAL_STORAGE_REQUEST: Ephemeral storage request (default: 1Gi)
            CODE_EXECUTOR_MAX_POD_POOL_SIZE: Maximum number of pods to create dynamically
            CODE_EXECUTOR_POD_NAME_PREFIX: Prefix for dynamically created pod names
            CODE_EXECUTOR_RUN_AS_USER: User ID
            CODE_EXECUTOR_RUN_AS_GROUP: Group ID
            CODE_EXECUTOR_FS_GROUP: Filesystem group ID
            CODE_EXECUTOR_SECURITY_THRESHOLD: Security policy threshold (NONE/LOW/MEDIUM/HIGH or 0/1/2/3; SAFE accepted as deprecated alias for NONE)
            CODE_EXECUTOR_YAML_POLICY_PATH: Path to custom YAML security policy file (optional)
            CODE_EXECUTOR_VERBOSE: Enable verbose logging (true/false)
            CODE_EXECUTOR_SKIP_ENVIRONMENT_SETUP: Skip environment setup (true/false)
            CODE_EXECUTOR_KUBECONFIG_PATH: Path to kubeconfig file (optional, takes priority over in-cluster config)
            CODE_EXECUTOR_SANDBOX_MODE: Sandbox mode (sandbox-shared/sandbox-jobs,
                default: sandbox-jobs)
            CODE_EXECUTOR_MAX_THREADS: Max threads per execution (default: 64)
            CODE_EXECUTOR_MAX_OPEN_FILES: Max open files per execution (default: 256)

        Returns:
            CodeExecutorConfig: Configuration instance with values from environment or defaults
        """

        # Helper to convert string to bool
        def str_to_bool(value: str) -> bool:
            return value.lower() in ("true", "1", "yes")

        return cls(
            execution_mode=os.getenv("CODE_EXECUTOR_EXECUTION_MODE", "sandbox"),
            workdir_base=os.getenv("CODE_EXECUTOR_WORKDIR_BASE", "/home/codemie"),
            namespace=os.getenv("CODE_EXECUTOR_NAMESPACE", "codemie-code-executor"),
            runtime_class_name=os.getenv("CODE_EXECUTOR_RUNTIME_CLASS_NAME", "gvisor"),
            tolerations=os.getenv("CODE_EXECUTOR_TOLERATIONS", ""),
            pod_annotations=os.getenv("CODE_EXECUTOR_POD_ANNOTATIONS", ""),
            docker_image=os.getenv("CODE_EXECUTOR_DOCKER_IMAGE", "codemie/codemie-code-executor:2.58.0"),
            execution_timeout=float(os.getenv("CODE_EXECUTOR_EXECUTION_TIMEOUT", "30.0")),
            session_timeout=float(os.getenv("CODE_EXECUTOR_SESSION_TIMEOUT", "300.0")),
            default_timeout=float(os.getenv("CODE_EXECUTOR_DEFAULT_TIMEOUT", "30.0")),
            memory_limit=os.getenv("CODE_EXECUTOR_MEMORY_LIMIT", "256Mi"),
            memory_request=os.getenv("CODE_EXECUTOR_MEMORY_REQUEST", "256Mi"),
            cpu_limit=os.getenv("CODE_EXECUTOR_CPU_LIMIT", "1"),
            cpu_request=os.getenv("CODE_EXECUTOR_CPU_REQUEST", "100m"),
            ephemeral_storage_limit=os.getenv("CODE_EXECUTOR_EPHEMERAL_STORAGE_LIMIT", "1Gi"),
            ephemeral_storage_request=os.getenv("CODE_EXECUTOR_EPHEMERAL_STORAGE_REQUEST", "1Gi"),
            max_pod_pool_size=int(os.getenv("CODE_EXECUTOR_MAX_POD_POOL_SIZE", "5")),
            pod_name_prefix=os.getenv("CODE_EXECUTOR_POD_NAME_PREFIX", "codemie-executor-"),
            run_as_user=int(os.getenv("CODE_EXECUTOR_RUN_AS_USER", "1001")),
            run_as_group=int(os.getenv("CODE_EXECUTOR_RUN_AS_GROUP", "1001")),
            fs_group=int(os.getenv("CODE_EXECUTOR_FS_GROUP", "1001")),
            security_threshold=os.getenv("CODE_EXECUTOR_SECURITY_THRESHOLD", "HIGH"),
            yaml_policy_path=os.getenv("CODE_EXECUTOR_YAML_POLICY_PATH", ""),
            verbose=str_to_bool(os.getenv("CODE_EXECUTOR_VERBOSE", "false")),
            keep_template=str_to_bool(os.getenv("CODE_EXECUTOR_KEEP_TEMPLATE", "true")),
            skip_environment_setup=str_to_bool(os.getenv("CODE_EXECUTOR_SKIP_ENVIRONMENT_SETUP", "false")),
            kubeconfig_path=os.getenv("CODE_EXECUTOR_KUBECONFIG_PATH", ""),
            sandbox_mode=os.getenv("CODE_EXECUTOR_SANDBOX_MODE", "sandbox-jobs"),
            max_threads=int(os.getenv("CODE_EXECUTOR_MAX_THREADS", "64")),
            max_open_files=int(os.getenv("CODE_EXECUTOR_MAX_OPEN_FILES", "256")),
            creator_env=os.getenv("ENV", "codemie"),
        )
