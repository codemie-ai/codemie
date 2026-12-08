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

import importlib
import importlib.util

import pytest

PKG = "codemie_tools.data_management.code_executor"
DELETED_MODULES = [
    "session_manager",
    "session_factory",
    "pod_discovery",
    "session_retry",
    "file_upload_service",
    "llm_sandbox",
]


def test_tool_and_runner_modules_import():
    importlib.import_module(f"{PKG}.code_executor_tool")
    importlib.import_module("codemie_tools.data_management.workspace.workspace_script_runner")


def test_package_does_not_export_llm_sandbox_patch():
    code_executor = importlib.import_module(PKG)
    assert "apply_llm_sandbox_patch" not in code_executor.__all__


@pytest.mark.parametrize("module", DELETED_MODULES)
def test_session_stack_module_is_gone(module):
    assert importlib.util.find_spec(f"{PKG}.{module}") is None
