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

"""Toolkits built by get_toolkit (outside the per-call pool): no default-branch lookup, no silent branch None."""

from unittest.mock import MagicMock, patch

import pytest
from langchain_core.tools import ToolException


def _configs(repo_type, link):
    return {"repo_type": repo_type, "repo_link": link, "token": "t", "base_branch": None}


def _fake_llm():
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    return FakeListChatModel(responses=[""])


class TestBitbucketToolkitWithoutBranch:
    """A Bitbucket toolkit built without base_branch must refuse writes instead of acting on branch None."""

    LINK = "https://bitbucket.org/org/repo"

    def _tool(self, tool_name, branch):
        from codemie_tools.git.bitbucket import bitbucket_openai_tools as bitbucket
        from codemie_tools.git.bitbucket.custom_bitbucket_wrapper import CustomBitbucketApiWrapper
        from codemie_tools.git.utils import GitCredentials

        wrapper = MagicMock(spec=CustomBitbucketApiWrapper)
        wrapper.active_branch = wrapper.base_branch = branch
        creds = GitCredentials(repo_type="bitbucket", repo_link=self.LINK, token="t", base_branch=branch)
        return getattr(bitbucket, tool_name)(repo_wrapper=wrapper, credentials=creds), wrapper

    @pytest.mark.parametrize(
        ("tool_name", "args", "client_call"),
        [
            ("CreateFileTool", {"file_path": "a", "file_contents": "x", "commit_message": "m"}, "sources.create"),
            ("DeleteFileTool", {"file_path": "a", "commit_message": "m"}, "sources.create"),
            ("CreateBitbucketBranchTool", {"branch_name": "feat"}, "branches.create"),
            ("CreatePRTool", {"pr_title": "t", "pr_body": "b", "source_branch": "feat"}, "pullrequests.create"),
        ],
    )
    def test_write_without_branch_raises_before_any_call(self, tool_name, args, client_call):
        tool, wrapper = self._tool(tool_name, None)
        with pytest.raises(ToolException, match="base_branch"):
            tool.execute(**args)
        owner, method = client_call.split(".")
        getattr(getattr(wrapper, owner), method).assert_not_called()

    def _toolkit_tool(self, tool_name, branch):
        from codemie_tools.git.bitbucket.bitbucket_toolkit import CustomBitbucketToolkit
        from codemie_tools.git.bitbucket.custom_bitbucket_wrapper import CustomBitbucketApiWrapper

        wrapper = MagicMock(spec=CustomBitbucketApiWrapper)
        wrapper.active_branch = wrapper.base_branch = branch
        wrapper.sources.read_file_or_directory_contents.return_value = "old"
        with patch("codemie_tools.git.bitbucket.bitbucket_toolkit.init_bitbucket_api_wrapper", return_value=wrapper):
            toolkit = CustomBitbucketToolkit.get_toolkit(_configs("bitbucket", self.LINK), llm_model=_fake_llm())
        return next(t for t in toolkit.get_tools() if t.name == tool_name), wrapper

    @pytest.mark.parametrize("tool_name", ["update_file", "update_file_diff"])
    def test_update_file_without_branch_raises_before_any_call(self, tool_name):
        """CR-007: UpdateFileBitbucketTool.update_file refuses to commit to branch None."""
        from codemie_tools.git.bitbucket.bitbucket_openai_tools import NO_BRANCH_MESSAGE

        tool, wrapper = self._toolkit_tool(tool_name, None)
        with pytest.raises(ToolException) as exc:
            tool.update_file("a", "new", "m")
        assert NO_BRANCH_MESSAGE in str(exc.value)
        wrapper.sources.create.assert_not_called()

    def test_update_file_run_without_branch_reports_no_branch(self):
        from codemie_tools.git.bitbucket.bitbucket_openai_tools import NO_BRANCH_MESSAGE

        tool, wrapper = self._toolkit_tool("update_file", None)
        output = str(tool.execute(file_path="a", task_details="change it", commit_message="m"))
        assert NO_BRANCH_MESSAGE in output
        wrapper.sources.create.assert_not_called()

    def test_update_file_with_configured_branch_uses_it(self):
        tool, wrapper = self._toolkit_tool("update_file", "develop")
        tool.update_file("a", "new", "m")
        assert wrapper.sources.create.call_args.args[0] == "develop"

    def test_write_with_configured_branch_uses_it(self):
        tool, wrapper = self._tool("CreateFileTool", "develop")
        tool.execute(file_path="a", file_contents="x", commit_message="m")
        assert wrapper.sources.create.call_args.args[0] == "develop"

    @pytest.mark.parametrize(
        ("tool_name", "tool_input", "client_call"),
        [
            ("create_file", {"file_path": "a", "file_contents": "x", "commit_message": "m"}, "sources.create"),
            ("delete_file", {"file_path": "a", "commit_message": "m"}, "sources.create"),
            ("create_branch", {"branch_name": "feat"}, "branches.create"),
            ("create_pull_request", {"pr_title": "t", "pr_body": "b", "source_branch": "feat"}, "pullrequests.create"),
        ],
    )
    def test_toolkit_write_tools_run_without_branch_report_no_branch(self, tool_name, tool_input, client_call):
        from codemie_tools.git.bitbucket.bitbucket_openai_tools import NO_BRANCH_MESSAGE
        from codemie_tools.git.bitbucket.bitbucket_toolkit import CustomBitbucketToolkit
        from codemie_tools.git.bitbucket.custom_bitbucket_wrapper import CustomBitbucketApiWrapper

        wrapper = MagicMock(spec=CustomBitbucketApiWrapper)
        wrapper.active_branch = wrapper.base_branch = None
        with patch("codemie_tools.git.bitbucket.bitbucket_toolkit.init_bitbucket_api_wrapper", return_value=wrapper):
            toolkit = CustomBitbucketToolkit.get_toolkit(_configs("bitbucket", self.LINK), llm_model=_fake_llm())
        tool = next(t for t in toolkit.get_tools() if t.name == tool_name)

        # tool.run handles the ToolException the way an agent sees it: as the tool's error output.
        output = str(tool.run(tool_input))

        assert output.startswith(f"Error calling tool: {tool_name}")
        assert NO_BRANCH_MESSAGE in output
        owner, method = client_call.split(".")
        getattr(getattr(wrapper, owner), method).assert_not_called()
