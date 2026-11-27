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

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
import requests
from langchain_core.language_models.fake_chat_models import FakeListChatModel

from codemie_tools.git.bitbucket.bitbucket_openai_tools import CreateBitbucketBranchTool, CreateFileTool
from codemie_tools.git.bitbucket.bitbucket_toolkit import CustomBitbucketToolkit
from codemie_tools.git.utils import GitCredentials, build_bitbucket_api_wrapper, validate_bitbucket

LINK = "https://bitbucket.org/ws/repo.git"


def _http_error(status: int) -> requests.HTTPError:
    return requests.HTTPError(response=MagicMock(status_code=status))


def test_tools_share_one_wrapper_after_failed_eager_init():
    configs = {"repo_link": LINK, "base_branch": "main", "token": "tok"}
    with patch("codemie_tools.git.utils.build_bitbucket_api_wrapper", side_effect=requests.ConnectionError()):
        toolkit = CustomBitbucketToolkit.get_toolkit(configs, FakeListChatModel(responses=["x"]))
    tools = {type(t): t for t in toolkit.get_tools()}

    wrapper = MagicMock(base_branch="main", active_branch="main")
    wrapper.branches.create.return_value.name = "feature-x"
    with patch("codemie_tools.git.utils.build_bitbucket_api_wrapper", return_value=wrapper) as build:
        tools[CreateBitbucketBranchTool].execute("feature-x")
        tools[CreateFileTool].execute("a.txt", "body", "msg")

    assert build.call_count == 1
    assert wrapper.sources.create.call_args.args[0] == "feature-x"


@pytest.mark.parametrize(
    ("token_name", "token", "retries_with"),
    [
        ("bb-user", "app-password", "bb-user"),
        ("x-bitbucket-api-token-auth", "ATATT-token", None),
        (None, "ATATT-token", None),
    ],
)
def test_401_retries_with_token_name_as_basic_auth(token_name, token, retries_with):
    creds = GitCredentials(repo_link=LINK, base_branch="main", token=token, token_name=token_name)
    ok = MagicMock()
    with patch("codemie_tools.git.utils.CustomBitbucketApiWrapper") as wrapper_cls:
        wrapper_cls.side_effect = [_http_error(401), ok]
        if retries_with:
            assert build_bitbucket_api_wrapper(creds) is ok
            assert wrapper_cls.call_args.kwargs["username"] == retries_with
        else:
            with pytest.raises(Exception, match="401"):
                build_bitbucket_api_wrapper(creds)
            assert wrapper_cls.call_count == 1


def test_non_401_is_not_retried():
    creds = GitCredentials(repo_link=LINK, base_branch="main", token="pw", token_name="bb-user")
    with patch("codemie_tools.git.utils.CustomBitbucketApiWrapper", side_effect=_http_error(404)) as wrapper_cls:
        with pytest.raises(Exception, match="404"):
            build_bitbucket_api_wrapper(creds)
    assert wrapper_cls.call_count == 1


def test_concurrent_lazy_recovery_builds_one_wrapper():
    creds = GitCredentials(repo_link=LINK, base_branch="main", token="tok")
    barrier = threading.Barrier(8)

    def slow_build(_creds):
        time.sleep(0.05)
        return MagicMock()

    def recover():
        barrier.wait()
        return validate_bitbucket(None, creds)

    with patch("codemie_tools.git.utils.build_bitbucket_api_wrapper", side_effect=slow_build) as build:
        with ThreadPoolExecutor(8) as pool:
            results = [f.result() for f in [pool.submit(recover) for _ in range(8)]]

    assert build.call_count == 1
    assert all(r is results[0] for r in results)
