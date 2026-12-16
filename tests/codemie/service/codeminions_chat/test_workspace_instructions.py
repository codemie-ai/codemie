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


"""The workspace block a minion's prompt gets at session start (EPMCDME-18557)."""

from codemie.service.codeminions.channel import files_contract as fc
from codemie.service.codeminions_chat.workspace_instructions import with_workspace_instructions, workspace_instructions


def test_the_block_names_the_folder_and_the_limits():
    block = workspace_instructions()

    assert fc.WORKSPACE_ROOT in block
    assert "do not make a Markdown link" in block
    assert f"{fc.LIMITS.sync_max_bytes // (1024 * 1024)} MB" in block
    assert str(fc.LIMITS.max_files) in block
    assert "symbolic link" in block and "secrets" in block and "refused" in block


def test_the_configured_prompt_is_kept_in_front():
    assert with_workspace_instructions("Be brief.  ").startswith("Be brief.\n\n## Workspace for the user")


def test_without_a_prompt_the_block_stands_alone():
    assert with_workspace_instructions(None) == workspace_instructions()
    assert with_workspace_instructions("  ") == workspace_instructions()
