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
from functools import cache
from pathlib import Path

from codemie_tools.data_management.code_executor.filesystem_policy import (
    extract_denial_events,
    render_runtime_prelude,
)


def build_guarded_python_script(
    customer_code: str,
    *,
    workspace_root: str,
    max_threads: int = 64,
    max_open_files: int = 256,
    extra_env: Mapping[str, str] | None = None,
) -> str:
    """The guarded wrapper of customer code.

    ``extra_env`` is set by the wrapper (never by customer code) for this run only and removed in a ``finally``.
    With ``extra_env`` the wrapper also deletes its own script file first, so the values do not stay on disk.
    """
    prelude = render_runtime_prelude(
        workspace_root,
        max_threads=max_threads,
        max_open_files=max_open_files,
    )
    lines = [prelude, "install_guard()"]
    if extra_env:
        lines = [
            "import os as _codemie_self_os",
            "try:",
            "    _codemie_self_os.remove(__file__)",
            "except (OSError, NameError):",
            "    pass",
            *lines,
        ]
        lines += ["import os as _codemie_os", f"_codemie_env = {dict(extra_env)!r}"]
    lines.append("try:")
    if extra_env:
        lines.append("    _codemie_os.environ.update(_codemie_env)")
    lines += [
        f"    exec(compile({customer_code!r}, '<customer_code>', 'exec'), {{'__name__': '__main__'}})",
        "except FilesystemAccessDenied as exc:",
        "    _emit_denial(exc)",
        "    raise SystemExit(1)",
    ]
    if extra_env:
        lines += [
            "finally:",
            "    for _codemie_key in _codemie_env:",
            "        _codemie_os.environ.pop(_codemie_key, None)",
        ]
    return "\n".join(lines)


_RUNTIME_SDK_DIR = Path(__file__).parent / "runtime_sdk"
_BOOTSTRAP_FUNCTION_MARKER = "def codemie_bootstrap("


@cache
def _read_sdk_source() -> str:
    return (_RUNTIME_SDK_DIR / "codemie_runtime_sdk.py").read_text(encoding="utf-8")


@cache
def _read_bootstrap_function_source() -> str:
    text = (_RUNTIME_SDK_DIR / "workspace_bootstrap.py").read_text(encoding="utf-8")
    return text[text.index(_BOOTSTRAP_FUNCTION_MARKER) :].strip()


def build_guarded_workspace_script(
    script_path: str,
    *,
    workspace_root: str,
    max_threads: int = 64,
    max_open_files: int = 256,
    sdk_config: Mapping[str, object] | None = None,
) -> str:
    """The guarded wrapper of a workspace script.

    ``sdk_config`` is the configuration the SDK gets in the sandbox (see ``ToolCallingSettings.sdk_config``); without
    it the SDK is present but tool calling is unavailable.
    """
    launcher = "\n".join(
        [
            _read_bootstrap_function_source(),
            f"codemie_bootstrap({_read_sdk_source()!r}, {dict(sdk_config or {})!r})",
            "del codemie_bootstrap",
            "import runpy",
            f"runpy.run_path({script_path!r}, run_name='__main__')",
        ]
    )
    return build_guarded_python_script(
        launcher,
        workspace_root=workspace_root,
        max_threads=max_threads,
        max_open_files=max_open_files,
    )
