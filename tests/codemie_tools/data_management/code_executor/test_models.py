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

"""Unit tests for CodeExecutor models."""

import logging
import os
import unittest
from unittest.mock import patch

import pytest
from llm_sandbox.security import SecurityIssueSeverity
from pydantic import ValidationError

from codemie_tools.data_management.code_executor import models
from codemie_tools.data_management.code_executor.models import (
    CodeExecutorConfig,
    ExecutionMode,
    SandboxMode,
)


class TestExecutionMode(unittest.TestCase):
    """Test suite for ExecutionMode enum."""

    def test_execution_mode_values(self):
        """Test ExecutionMode enum values."""
        assert ExecutionMode.SANDBOX.value == "sandbox"

    def test_execution_mode_is_string_enum(self):
        """Test that ExecutionMode inherits from str."""
        assert isinstance(ExecutionMode.SANDBOX, str)


class TestCodeExecutorConfigDefaults(unittest.TestCase):
    """Test suite for CodeExecutorConfig default values."""

    def test_default_values(self):
        """Test default configuration values."""
        config = CodeExecutorConfig()

        assert config.workdir_base == "/home/codemie"
        assert config.namespace == "codemie-code-executor"
        assert config.runtime_class_name == "gvisor"
        assert config.docker_image == "codemie/codemie-code-executor:2.58.0"
        assert config.execution_timeout == 30.0
        assert config.default_timeout == 30.0
        assert config.memory_limit == "256Mi"
        assert config.memory_request == "256Mi"
        assert config.cpu_limit == "1"
        assert config.cpu_request == "500m"
        assert config.max_pod_pool_size == 5
        assert config.pod_name_prefix == "codemie-executor-"
        assert config.run_as_user == 1001
        assert config.run_as_group == 1001
        assert config.fs_group == 1001
        assert config.security_threshold == SecurityIssueSeverity.HIGH
        assert config.yaml_policy_path == ""
        assert config.execution_mode == ExecutionMode.SANDBOX
        assert config.verbose is False
        assert config.kubeconfig_path == ""


class TestCodeExecutorConfigValidation(unittest.TestCase):
    """Test suite for CodeExecutorConfig validation."""

    def test_execution_timeout_must_be_positive(self):
        """Test that execution_timeout must be greater than 0."""
        with pytest.raises(ValueError):
            CodeExecutorConfig(execution_timeout=0)

        with pytest.raises(ValueError):
            CodeExecutorConfig(execution_timeout=-1)

    def test_default_timeout_must_be_positive(self):
        """Test that default_timeout must be greater than 0."""
        with pytest.raises(ValueError):
            CodeExecutorConfig(default_timeout=0)

        with pytest.raises(ValueError):
            CodeExecutorConfig(default_timeout=-1)

    def test_max_pod_pool_size_must_be_positive(self):
        """Test that max_pod_pool_size must be greater than 0."""
        with pytest.raises(ValueError):
            CodeExecutorConfig(max_pod_pool_size=0)

        with pytest.raises(ValueError):
            CodeExecutorConfig(max_pod_pool_size=-1)

    def test_run_as_user_must_be_positive(self):
        """Test that run_as_user must be greater than 0."""
        with pytest.raises(ValueError):
            CodeExecutorConfig(run_as_user=0)

        with pytest.raises(ValueError):
            CodeExecutorConfig(run_as_user=-1)

    def test_run_as_group_must_be_positive(self):
        """Test that run_as_group must be greater than 0."""
        with pytest.raises(ValueError):
            CodeExecutorConfig(run_as_group=0)

        with pytest.raises(ValueError):
            CodeExecutorConfig(run_as_group=-1)

    def test_fs_group_must_be_positive(self):
        """Test that fs_group must be greater than 0."""
        with pytest.raises(ValueError):
            CodeExecutorConfig(fs_group=0)

        with pytest.raises(ValueError):
            CodeExecutorConfig(fs_group=-1)


class TestCodeExecutorConfigExecutionModeValidator(unittest.TestCase):
    """Test suite for execution_mode field validator."""

    def test_execution_mode_from_string_sandbox(self):
        """Test execution_mode validation with 'sandbox' string."""
        config = CodeExecutorConfig(execution_mode="sandbox")
        assert config.execution_mode == ExecutionMode.SANDBOX

    def test_execution_mode_case_insensitive(self):
        """Test that execution_mode is case insensitive."""
        config = CodeExecutorConfig(execution_mode="SANDBOX")
        assert config.execution_mode == ExecutionMode.SANDBOX

    def test_execution_mode_from_enum(self):
        """Test execution_mode validation with enum value."""
        config = CodeExecutorConfig(execution_mode=ExecutionMode.SANDBOX)
        assert config.execution_mode == ExecutionMode.SANDBOX

    def test_execution_mode_invalid_string(self):
        """Test that invalid execution_mode string raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            CodeExecutorConfig(execution_mode="invalid")

        assert "Invalid execution_mode" in str(exc_info.value)
        assert "Only 'sandbox' is supported" in str(exc_info.value)

    def test_execution_mode_empty_defaults_to_sandbox(self):
        """Test that empty execution_mode defaults to SANDBOX."""
        config = CodeExecutorConfig(execution_mode="")
        assert config.execution_mode == ExecutionMode.SANDBOX

    def test_execution_mode_none_defaults_to_sandbox(self):
        """Test that None execution_mode defaults to SANDBOX."""
        config = CodeExecutorConfig(execution_mode=None)
        assert config.execution_mode == ExecutionMode.SANDBOX

    def test_execution_mode_from_string_local_is_rejected(self):
        """Test that local execution mode is no longer supported."""
        with pytest.raises(ValueError) as exc_info:
            CodeExecutorConfig(execution_mode="local")

        assert "Invalid execution_mode" in str(exc_info.value)
        assert "sandbox" in str(exc_info.value).lower()


class TestCodeExecutorConfigSecurityThresholdValidator(unittest.TestCase):
    """Test suite for security_threshold field validator."""

    def test_security_threshold_from_string_none(self):
        """Test security_threshold validation with 'NONE' string (primary name)."""
        config = CodeExecutorConfig(security_threshold="NONE")
        assert config.security_threshold == SecurityIssueSeverity.SAFE

    def test_security_threshold_safe_alias_accepted(self):
        """SAFE is a deprecated alias for NONE and must still be accepted."""
        config = CodeExecutorConfig(security_threshold="SAFE")
        assert config.security_threshold == SecurityIssueSeverity.SAFE

    def test_security_threshold_from_string_low(self):
        """Test security_threshold validation with 'LOW' string."""
        config = CodeExecutorConfig(security_threshold="LOW")
        assert config.security_threshold == SecurityIssueSeverity.LOW

    def test_security_threshold_from_string_medium(self):
        """Test security_threshold validation with 'MEDIUM' string."""
        config = CodeExecutorConfig(security_threshold="MEDIUM")
        assert config.security_threshold == SecurityIssueSeverity.MEDIUM

    def test_security_threshold_from_string_high(self):
        """Test security_threshold validation with 'HIGH' string."""
        config = CodeExecutorConfig(security_threshold="HIGH")
        assert config.security_threshold == SecurityIssueSeverity.HIGH

    def test_security_threshold_case_insensitive(self):
        """Test that security_threshold is case insensitive."""
        config = CodeExecutorConfig(security_threshold="low")
        assert config.security_threshold == SecurityIssueSeverity.LOW

    def test_security_threshold_from_enum(self):
        """Test security_threshold validation with enum value."""
        config = CodeExecutorConfig(security_threshold=SecurityIssueSeverity.MEDIUM)
        assert config.security_threshold == SecurityIssueSeverity.MEDIUM

    def test_security_threshold_from_integer(self):
        """Test security_threshold validation with integer value."""
        config = CodeExecutorConfig(security_threshold=0)
        assert config.security_threshold == SecurityIssueSeverity.SAFE

        config = CodeExecutorConfig(security_threshold=1)
        assert config.security_threshold == SecurityIssueSeverity.LOW

        config = CodeExecutorConfig(security_threshold=2)
        assert config.security_threshold == SecurityIssueSeverity.MEDIUM

        config = CodeExecutorConfig(security_threshold=3)
        assert config.security_threshold == SecurityIssueSeverity.HIGH

    def test_security_threshold_invalid_string(self):
        """Test that invalid security_threshold string raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            CodeExecutorConfig(security_threshold="INVALID")

        assert "Invalid security_threshold" in str(exc_info.value)
        assert "NONE, LOW, MEDIUM, HIGH" in str(exc_info.value)

    def test_security_threshold_invalid_integer(self):
        """Test that invalid security_threshold integer raises ValueError."""
        with pytest.raises(ValueError) as exc_info:
            CodeExecutorConfig(security_threshold=99)

        assert "Invalid security_threshold" in str(exc_info.value)

    def test_security_threshold_none_for_unrestricted(self):
        """Test that None security_threshold is no longer accepted."""
        with pytest.raises(ValueError) as exc_info:
            CodeExecutorConfig(security_threshold=None)

        assert "security_threshold" in str(exc_info.value)

    def test_security_threshold_empty_string_for_unrestricted(self):
        """Test that empty string security_threshold is no longer accepted."""
        with pytest.raises(ValueError) as exc_info:
            CodeExecutorConfig(security_threshold="")

        assert "security_threshold" in str(exc_info.value)
        assert "NONE, LOW, MEDIUM, HIGH" in str(exc_info.value)


class TestCodeExecutorConfigFromEnv(unittest.TestCase):
    """Test suite for from_env class method."""

    def test_from_env_with_defaults(self):
        """Test from_env with no environment variables set."""
        with patch.dict(os.environ, {}, clear=True):
            config = CodeExecutorConfig.from_env()

            assert config.execution_mode == ExecutionMode.SANDBOX
            assert config.workdir_base == "/home/codemie"
            assert config.namespace == "codemie-code-executor"

    def test_from_env_with_local_execution_mode_is_rejected(self):
        """Test from_env rejects deprecated local execution mode."""
        with patch.dict(os.environ, {"CODE_EXECUTOR_EXECUTION_MODE": "local"}, clear=True):
            with pytest.raises(ValueError) as exc_info:
                CodeExecutorConfig.from_env()

        assert "Invalid execution_mode" in str(exc_info.value)

    def test_from_env_execution_mode(self):
        """Test from_env with CODE_EXECUTOR_EXECUTION_MODE."""
        with patch.dict(os.environ, {"CODE_EXECUTOR_EXECUTION_MODE": "sandbox"}):
            config = CodeExecutorConfig.from_env()
            assert config.execution_mode == ExecutionMode.SANDBOX

    def test_from_env_workdir_base(self):
        """Test from_env with CODE_EXECUTOR_WORKDIR_BASE."""
        with patch.dict(os.environ, {"CODE_EXECUTOR_WORKDIR_BASE": "/custom/workdir"}):
            config = CodeExecutorConfig.from_env()
            assert config.workdir_base == "/custom/workdir"

    def test_from_env_namespace(self):
        """Test from_env with CODE_EXECUTOR_NAMESPACE."""
        with patch.dict(os.environ, {"CODE_EXECUTOR_NAMESPACE": "custom-namespace"}):
            config = CodeExecutorConfig.from_env()
            assert config.namespace == "custom-namespace"

    def test_from_env_runtime_class_name_default(self):
        """Test from_env uses gvisor as default runtimeClassName."""
        with patch.dict(os.environ, {}, clear=True):
            config = CodeExecutorConfig.from_env()
            assert config.runtime_class_name == "gvisor"

    def test_from_env_runtime_class_name_override(self):
        """Test from_env with CODE_EXECUTOR_RUNTIME_CLASS_NAME."""
        with patch.dict(os.environ, {"CODE_EXECUTOR_RUNTIME_CLASS_NAME": "kata-containers"}):
            config = CodeExecutorConfig.from_env()
            assert config.runtime_class_name == "kata-containers"

    def test_from_env_docker_image(self):
        """Test from_env with CODE_EXECUTOR_DOCKER_IMAGE."""
        with patch.dict(os.environ, {"CODE_EXECUTOR_DOCKER_IMAGE": "custom-image:1.0"}):
            config = CodeExecutorConfig.from_env()
            assert config.docker_image == "custom-image:1.0"

    def test_from_env_timeouts(self):
        """Test from_env with timeout environment variables."""
        with patch.dict(
            os.environ,
            {
                "CODE_EXECUTOR_EXECUTION_TIMEOUT": "60.0",
                "CODE_EXECUTOR_DEFAULT_TIMEOUT": "45.0",
            },
        ):
            config = CodeExecutorConfig.from_env()
            assert config.execution_timeout == 60.0
            assert config.default_timeout == 45.0

    def test_from_env_resource_limits(self):
        """Test from_env with resource limit environment variables."""
        with patch.dict(
            os.environ,
            {
                "CODE_EXECUTOR_MEMORY_LIMIT": "512Mi",
                "CODE_EXECUTOR_MEMORY_REQUEST": "512Mi",
                "CODE_EXECUTOR_CPU_LIMIT": "2",
                "CODE_EXECUTOR_CPU_REQUEST": "1",
            },
        ):
            config = CodeExecutorConfig.from_env()
            assert config.memory_limit == "512Mi"
            assert config.memory_request == "512Mi"
            assert config.cpu_limit == "2"
            assert config.cpu_request == "1"

    def test_from_env_pod_pool_config(self):
        """Test from_env with pod pool configuration."""
        with patch.dict(
            os.environ, {"CODE_EXECUTOR_MAX_POD_POOL_SIZE": "10", "CODE_EXECUTOR_POD_NAME_PREFIX": "custom-executor-"}
        ):
            config = CodeExecutorConfig.from_env()
            assert config.max_pod_pool_size == 10
            assert config.pod_name_prefix == "custom-executor-"

    def test_from_env_security_config(self):
        """Test from_env with security configuration."""
        with patch.dict(
            os.environ,
            {
                "CODE_EXECUTOR_RUN_AS_USER": "2000",
                "CODE_EXECUTOR_RUN_AS_GROUP": "2000",
                "CODE_EXECUTOR_FS_GROUP": "2000",
                "CODE_EXECUTOR_SECURITY_THRESHOLD": "HIGH",
                "CODE_EXECUTOR_YAML_POLICY_PATH": "/path/to/policy.yaml",
            },
        ):
            config = CodeExecutorConfig.from_env()
            assert config.run_as_user == 2000
            assert config.run_as_group == 2000
            assert config.fs_group == 2000
            assert config.security_threshold == SecurityIssueSeverity.HIGH
            assert config.yaml_policy_path == "/path/to/policy.yaml"

    def test_from_env_boolean_flags(self):
        """Test from_env with boolean flag environment variables."""
        with patch.dict(
            os.environ,
            {
                "CODE_EXECUTOR_VERBOSE": "true",
            },
        ):
            config = CodeExecutorConfig.from_env()
            assert config.verbose is True

    def test_from_env_kubeconfig_path(self):
        """Test from_env with CODE_EXECUTOR_KUBECONFIG_PATH."""
        with patch.dict(os.environ, {"CODE_EXECUTOR_KUBECONFIG_PATH": "/path/to/kubeconfig"}):
            config = CodeExecutorConfig.from_env()
            assert config.kubeconfig_path == "/path/to/kubeconfig"

    def test_from_env_str_to_bool_variations(self):
        """Test from_env boolean conversion with various string values."""
        # Test "true"
        with patch.dict(os.environ, {"CODE_EXECUTOR_VERBOSE": "true"}):
            config = CodeExecutorConfig.from_env()
            assert config.verbose is True

        # Test "1"
        with patch.dict(os.environ, {"CODE_EXECUTOR_VERBOSE": "1"}):
            config = CodeExecutorConfig.from_env()
            assert config.verbose is True

        # Test "yes"
        with patch.dict(os.environ, {"CODE_EXECUTOR_VERBOSE": "yes"}):
            config = CodeExecutorConfig.from_env()
            assert config.verbose is True

        # Test "false"
        with patch.dict(os.environ, {"CODE_EXECUTOR_VERBOSE": "false"}):
            config = CodeExecutorConfig.from_env()
            assert config.verbose is False

        # Test "0"
        with patch.dict(os.environ, {"CODE_EXECUTOR_VERBOSE": "0"}):
            config = CodeExecutorConfig.from_env()
            assert config.verbose is False


class TestCodeExecutorConfigCustomValues(unittest.TestCase):
    """Test suite for custom configuration values."""

    def test_custom_workdir_base(self):
        """Test creating config with custom workdir_base."""
        config = CodeExecutorConfig(workdir_base="/custom/path")
        assert config.workdir_base == "/custom/path"

    def test_custom_namespace(self):
        """Test creating config with custom namespace."""
        config = CodeExecutorConfig(namespace="my-namespace")
        assert config.namespace == "my-namespace"

    def test_custom_docker_image(self):
        """Test creating config with custom docker_image."""
        config = CodeExecutorConfig(docker_image="my-image:latest")
        assert config.docker_image == "my-image:latest"

    def test_custom_timeouts(self):
        """Test creating config with custom timeout values."""
        config = CodeExecutorConfig(execution_timeout=60.0, default_timeout=45.0)
        assert config.execution_timeout == 60.0
        assert config.default_timeout == 45.0

    def test_custom_resource_limits(self):
        """Test creating config with custom resource limits."""
        config = CodeExecutorConfig(memory_limit="1Gi", memory_request="512Mi", cpu_limit="2", cpu_request="1")
        assert config.memory_limit == "1Gi"
        assert config.memory_request == "512Mi"
        assert config.cpu_limit == "2"
        assert config.cpu_request == "1"

    def test_custom_pod_pool_size(self):
        """Test creating config with custom max_pod_pool_size."""
        config = CodeExecutorConfig(max_pod_pool_size=10)
        assert config.max_pod_pool_size == 10

    def test_custom_pod_name_prefix(self):
        """Test creating config with custom pod_name_prefix."""
        config = CodeExecutorConfig(pod_name_prefix="my-executor-")
        assert config.pod_name_prefix == "my-executor-"

    def test_custom_security_settings(self):
        """Test creating config with custom security settings."""
        config = CodeExecutorConfig(run_as_user=2000, run_as_group=2000, fs_group=2000)
        assert config.run_as_user == 2000
        assert config.run_as_group == 2000
        assert config.fs_group == 2000


class TestSandboxOnlyRuntimeValidation(unittest.TestCase):
    @patch.dict(os.environ, {"CODE_EXECUTOR_EXECUTION_MODE": "sandbox"})
    def test_from_env_accepts_sandbox_mode(self):
        CodeExecutorConfig.from_env()

    @patch.dict(os.environ, {"CODE_EXECUTOR_EXECUTION_MODE": "local"})
    def test_from_env_rejects_local_mode(self):
        with pytest.raises(ValueError):
            CodeExecutorConfig.from_env()


class TestRuntimeClassNameValidator(unittest.TestCase):
    """Test suite for runtime_class_name field validator."""

    def test_runtime_class_name_none_string_normalised_to_none(self):
        config = CodeExecutorConfig(runtime_class_name="none")
        assert config.runtime_class_name is None

    def test_runtime_class_name_empty_string_normalised_to_none(self):
        config = CodeExecutorConfig(runtime_class_name="")
        assert config.runtime_class_name is None

    def test_runtime_class_name_none_value_normalised_to_none(self):
        config = CodeExecutorConfig(runtime_class_name=None)
        assert config.runtime_class_name is None

    def test_runtime_class_name_default_preserved(self):
        config = CodeExecutorConfig()
        assert config.runtime_class_name == "gvisor"

    def test_runtime_class_name_custom_value_preserved(self):
        config = CodeExecutorConfig(runtime_class_name="kata-containers")
        assert config.runtime_class_name == "kata-containers"

    def test_from_env_runtime_class_name_none_string(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_RUNTIME_CLASS_NAME": "none"}, clear=False):
            config = CodeExecutorConfig.from_env()
        assert config.runtime_class_name is None

    def test_from_env_runtime_class_name_empty_string(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_RUNTIME_CLASS_NAME": ""}, clear=False):
            config = CodeExecutorConfig.from_env()
        assert config.runtime_class_name is None


class TestTolerationsValidator(unittest.TestCase):
    """Test suite for tolerations field validator."""

    def test_tolerations_none_normalised_to_none(self):
        config = CodeExecutorConfig(tolerations=None)
        assert config.tolerations is None

    def test_tolerations_empty_string_normalised_to_none(self):
        config = CodeExecutorConfig(tolerations="")
        assert config.tolerations is None

    def test_tolerations_empty_list_normalised_to_none(self):
        config = CodeExecutorConfig(tolerations=[])
        assert config.tolerations is None

    def test_tolerations_default_is_none(self):
        config = CodeExecutorConfig()
        assert config.tolerations is None

    def test_tolerations_list_of_dicts_preserved(self):
        tolerations = [{"key": "dedicated", "operator": "Equal", "value": "codemie", "effect": "NoSchedule"}]
        config = CodeExecutorConfig(tolerations=tolerations)
        assert config.tolerations == tolerations

    def test_tolerations_json_string_parsed(self):
        json_tolerations = '[{"key": "dedicated", "operator": "Equal", "value": "codemie", "effect": "NoSchedule"}]'
        config = CodeExecutorConfig(tolerations=json_tolerations)
        assert config.tolerations == [
            {"key": "dedicated", "operator": "Equal", "value": "codemie", "effect": "NoSchedule"}
        ]

    def test_tolerations_invalid_json_string_raises(self):
        with pytest.raises(ValueError):
            CodeExecutorConfig(tolerations="not-json")

    def test_tolerations_non_list_json_raises(self):
        with pytest.raises(ValueError):
            CodeExecutorConfig(tolerations='{"key": "dedicated"}')

    def test_from_env_tolerations_default(self):
        with patch.dict(os.environ, {}, clear=True):
            config = CodeExecutorConfig.from_env()
        assert config.tolerations is None

    def test_from_env_tolerations_json_string(self):
        json_tolerations = '[{"key": "dedicated", "operator": "Equal", "value": "codemie", "effect": "NoSchedule"}]'
        with patch.dict(os.environ, {"CODE_EXECUTOR_TOLERATIONS": json_tolerations}, clear=False):
            config = CodeExecutorConfig.from_env()
        assert config.tolerations == [
            {"key": "dedicated", "operator": "Equal", "value": "codemie", "effect": "NoSchedule"}
        ]

    def test_from_env_tolerations_empty_string(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_TOLERATIONS": ""}, clear=False):
            config = CodeExecutorConfig.from_env()
        assert config.tolerations is None


class TestPodAnnotationsValidator(unittest.TestCase):
    """Test suite for pod_annotations field validator."""

    DD = {"admission.datadoghq.com/python-lib.version": "v4.15.2"}
    INVALID_TYPE = "Invalid pod_annotations type"
    INVALID_KEY = "Invalid pod_annotations key"

    def test_default_is_none(self):
        assert CodeExecutorConfig().pod_annotations is None

    def test_empty_inputs_normalised_to_none(self):
        for empty in (None, "", "  ", {}):
            assert CodeExecutorConfig(pod_annotations=empty).pod_annotations is None

    def test_dict_preserved(self):
        assert CodeExecutorConfig(pod_annotations=self.DD).pod_annotations == self.DD

    def test_json_string_parsed(self):
        config = CodeExecutorConfig(pod_annotations='{"admission.datadoghq.com/python-lib.version": "v4.15.2"}')
        assert config.pod_annotations == self.DD

    def test_dotted_prefix_and_name_accepted(self):
        annotations = {"a.b.io/c.d-e_f": "x"}
        assert CodeExecutorConfig(pod_annotations=annotations).pod_annotations == annotations

    def test_unprefixed_key_accepted(self):
        assert CodeExecutorConfig(pod_annotations={"team": "x"}).pod_annotations == {"team": "x"}

    def test_empty_string_value_kept(self):
        assert CodeExecutorConfig(pod_annotations={"a.io/x": ""}).pod_annotations == {"a.io/x": ""}

    def test_invalid_json_raises(self):
        with pytest.raises(ValidationError, match="Invalid pod_annotations JSON"):
            CodeExecutorConfig(pod_annotations="not-json")

    def test_json_null_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_TYPE):
            CodeExecutorConfig(pod_annotations="null")

    def test_json_list_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_TYPE):
            CodeExecutorConfig(pod_annotations='["a"]')

    def test_json_number_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_TYPE):
            CodeExecutorConfig(pod_annotations="5")

    def test_empty_list_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_TYPE):
            CodeExecutorConfig(pod_annotations=[])

    def test_empty_json_list_string_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_TYPE):
            CodeExecutorConfig(pod_annotations="[]")

    def test_empty_tuple_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_TYPE):
            CodeExecutorConfig(pod_annotations=())

    def test_empty_set_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_TYPE):
            CodeExecutorConfig(pod_annotations=set())

    def test_from_env_empty_json_list_raises(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_POD_ANNOTATIONS": "[]"}, clear=False):
            with pytest.raises(ValidationError, match=self.INVALID_TYPE):
                CodeExecutorConfig.from_env()

    def test_name_with_trailing_newline_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_KEY):
            CodeExecutorConfig(pod_annotations={"a.io/name\n": "x"})

    def test_prefix_with_trailing_newline_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_KEY):
            CodeExecutorConfig(pod_annotations={"a.io\n/name": "x"})

    def test_int_value_raises_naming_key(self):
        with pytest.raises(ValidationError, match="a.io/n"):
            CodeExecutorConfig(pod_annotations={"a.io/n": 5})

    def test_bool_value_raises_naming_key(self):
        with pytest.raises(ValidationError, match="a.io/b"):
            CodeExecutorConfig(pod_annotations={"a.io/b": True})

    def test_key_with_two_slashes_raises(self):
        with pytest.raises(ValidationError, match="a/b/c"):
            CodeExecutorConfig(pod_annotations={"a/b/c": "x"})

    def test_overlong_name_raises(self):
        key = "a.io/" + "n" * 64
        with pytest.raises(ValidationError, match="n{64}"):
            CodeExecutorConfig(pod_annotations={key: "x"})

    def test_name_ending_with_dash_raises(self):
        with pytest.raises(ValidationError, match="a.io/name-"):
            CodeExecutorConfig(pod_annotations={"a.io/name-": "x"})

    def test_overlong_prefix_raises(self):
        key = "a" * 254 + "/name"
        with pytest.raises(ValidationError, match=self.INVALID_KEY):
            CodeExecutorConfig(pod_annotations={key: "x"})

    def test_empty_key_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_KEY):
            CodeExecutorConfig(pod_annotations={"": "x"})

    def test_non_str_key_raises(self):
        with pytest.raises(ValidationError, match=self.INVALID_KEY):
            CodeExecutorConfig(pod_annotations={1: "x"})

    def test_from_env_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert CodeExecutorConfig.from_env().pod_annotations is None

    def test_from_env_json(self):
        env = {"CODE_EXECUTOR_POD_ANNOTATIONS": '{"admission.datadoghq.com/python-lib.version": "v4.15.2"}'}
        with patch.dict(os.environ, env, clear=False):
            assert CodeExecutorConfig.from_env().pod_annotations == self.DD

    def test_from_env_empty_string(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_POD_ANNOTATIONS": ""}, clear=False):
            assert CodeExecutorConfig.from_env().pod_annotations is None


class TestSandboxMode(unittest.TestCase):
    """Test suite for SandboxMode enum."""

    def test_sandbox_mode_values(self):
        assert SandboxMode.JOBS.value == "sandbox-jobs"

    def test_sandbox_mode_is_string_enum(self):
        assert isinstance(SandboxMode.JOBS, str)


class TestSandboxModeValidation(unittest.TestCase):
    """Test suite for sandbox_mode field validator on CodeExecutorConfig."""

    def test_default_sandbox_mode_is_jobs(self):
        config = CodeExecutorConfig()
        assert config.sandbox_mode == SandboxMode.JOBS

    def test_sandbox_mode_string_jobs(self):
        config = CodeExecutorConfig(sandbox_mode="sandbox-jobs")
        assert config.sandbox_mode == SandboxMode.JOBS

    def test_sandbox_mode_empty_defaults_to_jobs(self):
        config = CodeExecutorConfig(sandbox_mode="")
        assert config.sandbox_mode == SandboxMode.JOBS

    def test_sandbox_mode_pods_isolated_string_no_longer_valid(self):
        with pytest.raises(ValueError):
            CodeExecutorConfig(sandbox_mode="sandbox-pods-isolated")

    def test_sandbox_mode_invalid_raises(self):
        with pytest.raises(ValueError):
            CodeExecutorConfig(sandbox_mode="sandbox-other")

    def test_sandbox_mode_enum_passthrough(self):
        config = CodeExecutorConfig(sandbox_mode=SandboxMode.JOBS)
        assert config.sandbox_mode == SandboxMode.JOBS


class TestSandboxModeFromEnv(unittest.TestCase):
    """Test suite for CODE_EXECUTOR_SANDBOX_MODE env var."""

    def test_from_env_default_is_jobs(self):
        with patch.dict(os.environ, {}, clear=True):
            config = CodeExecutorConfig.from_env()
            assert config.sandbox_mode == SandboxMode.JOBS

    def test_from_env_reads_sandbox_mode_jobs(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_SANDBOX_MODE": "sandbox-jobs"}, clear=True):
            config = CodeExecutorConfig.from_env()
            assert config.sandbox_mode == SandboxMode.JOBS

    def test_from_env_invalid_raises(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_SANDBOX_MODE": "bogus"}, clear=True):
            with pytest.raises(ValueError):
                CodeExecutorConfig.from_env()


class TestResourceLimitFields(unittest.TestCase):
    """Test suite for in-process resource limit fields (RLIMIT_NPROC / RLIMIT_NOFILE)."""

    def test_max_threads_default(self):
        config = CodeExecutorConfig()
        assert config.max_threads == 64

    def test_max_open_files_default(self):
        config = CodeExecutorConfig()
        assert config.max_open_files == 256

    def test_max_threads_must_be_positive(self):
        with pytest.raises(ValueError):
            CodeExecutorConfig(max_threads=0)

    def test_max_open_files_must_be_positive(self):
        with pytest.raises(ValueError):
            CodeExecutorConfig(max_open_files=0)

    def test_from_env_reads_max_threads(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_MAX_THREADS": "16"}):
            config = CodeExecutorConfig.from_env()
        assert config.max_threads == 16

    def test_from_env_reads_max_open_files(self):
        with patch.dict(os.environ, {"CODE_EXECUTOR_MAX_OPEN_FILES": "32"}):
            config = CodeExecutorConfig.from_env()
        assert config.max_open_files == 32


@pytest.fixture
def shared_warning_records(monkeypatch):
    monkeypatch.setattr(models, "_SHARED_MODE_WARNED", False)
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    models.logger.addHandler(handler)
    yield lambda: [r for r in records if r.levelno == logging.WARNING]
    models.logger.removeHandler(handler)


@pytest.mark.parametrize("value", ["sandbox-shared", "Sandbox-SHARED"])
def test_sandbox_shared_resolves_to_jobs_with_warning(value, shared_warning_records):
    config = CodeExecutorConfig(sandbox_mode=value)

    assert config.sandbox_mode is SandboxMode.JOBS
    warnings = shared_warning_records()
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "sandbox-shared" in message
    assert "remove" in message
    assert "Migration: sandbox-shared removed (EPMCDME-15425)" in message
    assert "domain=code_executor" in message


def test_sandbox_shared_warning_once_per_process(shared_warning_records):
    with patch.dict(os.environ, {"CODE_EXECUTOR_SANDBOX_MODE": "sandbox-shared"}, clear=True):
        CodeExecutorConfig.from_env()
        CodeExecutorConfig.from_env()

    assert len(shared_warning_records()) == 1


@pytest.mark.parametrize("value", [None, "", "sandbox-jobs"])
def test_jobs_or_empty_no_warning(value, shared_warning_records):
    env = {} if value is None else {"CODE_EXECUTOR_SANDBOX_MODE": value}
    with patch.dict(os.environ, env, clear=True):
        config = CodeExecutorConfig.from_env()

    assert config.sandbox_mode is SandboxMode.JOBS
    assert shared_warning_records() == []


@pytest.mark.parametrize("value", ["foo", "pods-isolated"])
def test_unknown_mode_raises(value):
    with pytest.raises(ValueError) as exc_info:
        CodeExecutorConfig(sandbox_mode=value)

    assert "sandbox-jobs" in str(exc_info.value)
    assert "sandbox-shared" not in str(exc_info.value)


@pytest.mark.parametrize("field", ["session_timeout", "keep_template", "skip_environment_setup"])
def test_shared_only_fields_removed(field):
    assert field not in CodeExecutorConfig.model_fields
