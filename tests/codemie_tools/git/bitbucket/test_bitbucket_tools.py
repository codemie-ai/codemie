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

from unittest.mock import MagicMock, patch

import pytest

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from codemie_tools.git.bitbucket.bitbucket_openai_tools import (
    CreateBitbucketBranchTool,
    CreatePullRequestChangeComment,
    CreateFileTool,
    GetPullRequestChanges,
    OpenAIUpdateFileWholeTool,
    SetActiveBranchTool,
    CreatePRTool,
    DeleteFileTool,
    ListBranchesTool,
)
from codemie_tools.git.utils import GitCredentials


@pytest.fixture
def creds():
    return GitCredentials(repo_link="https://bitbucket.org/ws/repo.git", base_branch="main", token="tok")


@pytest.fixture
def wrapper():
    with patch("codemie_tools.git.utils.build_bitbucket_api_wrapper") as build:
        w = MagicMock()
        w.active_branch = "feature"
        w.base_branch = "main"
        build.return_value = w
        yield w


def test_list_branches_after_reinit(creds, wrapper):
    branch = MagicMock()
    branch.name = "main"
    wrapper.branches.each.return_value = [branch]
    tool = ListBranchesTool(repo_wrapper=None, credentials=creds)
    assert "Found 1 branches" in tool.execute()
    assert tool.repo_wrapper is wrapper


def test_write_tools_use_wrapper(creds, wrapper):
    CreateFileTool(repo_wrapper=None, credentials=creds).execute("a.txt", "body", "msg")
    wrapper.sources.create.assert_called_once_with(
        "feature", "msg", file_path_to_create_or_update="a.txt", file_content_to_create_or_update="body"
    )
    DeleteFileTool(repo_wrapper=None, credentials=creds).execute("a.txt", "rm")
    wrapper.sources.create.assert_called_with("feature", "rm", "a.txt")
    wrapper.pullrequests.create.return_value.id = 7
    assert "7" in CreatePRTool(repo_wrapper=None, credentials=creds).execute("t", "b", "feature")
    wrapper.pullrequests.create.assert_called_once_with("t", "feature", "main", "b")


def test_update_file_tool_uses_wrapper(creds, wrapper):
    tool = OpenAIUpdateFileWholeTool(repo_wrapper=None, credentials=creds, llm_model=FakeListChatModel(responses=["x"]))
    wrapper.sources.read_file_or_directory_contents.return_value = "old"
    assert tool.read_file("a.txt") == "old"
    assert tool.repo_wrapper is wrapper
    tool.repo_wrapper = None
    tool.update_file("a.txt", "new", "msg")
    wrapper.sources.create.assert_called_once_with(
        "feature", "msg", file_path_to_create_or_update="a.txt", file_content_to_create_or_update="new"
    )
    assert tool.repo_wrapper is wrapper


def test_create_branch_tool_uses_wrapper(creds, wrapper):
    wrapper.branches.create.return_value.name = "nb"
    tool = CreateBitbucketBranchTool(repo_wrapper=None, credentials=creds)
    assert "nb" in tool.execute("nb")
    wrapper.branches.create.assert_called_once_with(name="nb", commit="main")
    assert tool.repo_wrapper is wrapper


def test_set_active_branch_tool_uses_wrapper(creds, wrapper):
    wrapper.branches.get.return_value.name = "dev"
    tool = SetActiveBranchTool(repo_wrapper=None, credentials=creds)
    assert "dev" in tool.execute("dev")
    wrapper.branches.get.assert_called_once_with("dev")
    assert tool.repo_wrapper is wrapper


def test_get_pr_changes_tool_uses_wrapper(creds, wrapper):
    pr = wrapper.pullrequests.get.return_value
    pr.title, pr.description = "T", "D"
    pr.diff.return_value = "DIFF"
    tool = GetPullRequestChanges(repo_wrapper=None, credentials=creds)
    assert "DIFF" in tool.execute("5")
    wrapper.pullrequests.get.assert_called_once_with("5")
    assert tool.repo_wrapper is wrapper


def test_pr_comment_tool_uses_wrapper(creds, wrapper):
    tool = CreatePullRequestChangeComment(repo_wrapper=None, credentials=creds)
    tool.execute("5", "a.txt", 3, "hi")
    wrapper.pullrequests.get.return_value.comment.assert_called_once_with(
        {"file_path": "a.txt", "line_number": 3, "content": "hi"}
    )
    assert tool.repo_wrapper is wrapper
