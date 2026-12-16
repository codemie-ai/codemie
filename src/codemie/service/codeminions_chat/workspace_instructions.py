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


"""The workspace instructions a minion gets when its session starts (EPMCDME-18557).

The configured prompt is kept; a short block is appended that names the workspace folder, says that everything in it is
visible to the user in the chat, how to mention a file, and the limits that apply to files, so a file is not
refused for its size without the minion knowing the limit in advance."""

from __future__ import annotations

from codemie.service.codeminions.channel import files_contract as fc

_MIB = 1024 * 1024


def workspace_instructions() -> str:
    """The block appended to the configured prompt; the limits are read from the file contract."""
    root = fc.WORKSPACE_ROOT
    return (
        "## Workspace for the user\n"
        f"The folder {root} is shared with the user: everything you save there is shown to the user in the chat.\n"
        f"- Save every file the user must see (reports, exports, generated documents) in {root}; "
        "files kept anywhere else are not visible to the user.\n"
        "- Name a file you produced by its name and do not make a Markdown link to it: the user sees the files of the "
        "turn as cards under your answer.\n"
        f"- Keep each file below {fc.LIMITS.sync_max_bytes // _MIB} MB and the folder at most {fc.LIMITS.max_files} "
        "files. A larger file, a symbolic link, or a file with secrets is skipped and shown to the user as refused. "
        "If you must produce something larger, split or compress it and tell the user.\n"
        f"- Files the user uploads appear in {root} before your turn starts."
    )


def with_workspace_instructions(prompt: str | None) -> str:
    """The configured prompt followed by the workspace block."""
    block = workspace_instructions()
    return f"{prompt.rstrip()}\n\n{block}" if prompt and prompt.strip() else block
