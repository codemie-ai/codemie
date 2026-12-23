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


import pytest

from codemie_tools.core.project_management.jira.origin import same_host, same_origin


def test_same_origin_accepts_same_scheme_and_host():
    assert same_origin("https://jira.example.com/secure/attachment/1/a.pdf", ["https://jira.example.com"])


def test_same_origin_rejects_suffix_host_spoof():
    assert not same_origin("https://jira.example.com.evil.net/x", ["https://jira.example.com"])


def test_same_origin_rejects_different_scheme():
    assert not same_origin("http://jira.example.com/x", ["https://jira.example.com"])


def test_same_origin_accepts_cloud_gateway_when_allowed():
    gateway = "https://api.atlassian.example/ex/jira/cloud-id"
    assert same_origin(
        "https://api.atlassian.example/ex/jira/cloud-id/rest/api/3/attachment/content/1",
        [
            "https://jira.example.com",
            gateway,
        ],
    )


def test_same_origin_rejects_gateway_when_not_allowed():
    assert not same_origin("https://api.atlassian.example/x", ["https://jira.example.com"])


def test_same_origin_unparseable_url_is_false():
    assert not same_origin("http://[bad", ["https://jira.example.com"])


def test_same_origin_gateway_base_pins_the_cloud_id():
    gateway = ["https://api.atlassian.example/ex/jira/cloud-id"]
    assert same_origin("https://api.atlassian.example/ex/jira/cloud-id", gateway)
    assert not same_origin("https://api.atlassian.example/ex/jira/other-cloud/rest/api/3/x", gateway)
    assert not same_origin("https://api.atlassian.example/ex/jira/cloud-id-2/rest/api/3/x", gateway)


@pytest.mark.parametrize(
    "path",
    [
        "/jira/secure/attachment/../../../admin",
        "/jira/secure/attachment/%2e%2e/%2e%2e/admin",
        "/jira/secure/attachment/%2E%2e/x",
        "/jira/secure/attachment/..%2fadmin",
        "/jira/secure/attachment/..%5cadmin",
        "/jira\b/secure/attachment/a\b",
        "/jira/secure/attachment/./x",
        "/jira/secure//attachment/1",
        "/jira/secure/attachment;jsessionid=1/x",
    ],
)
def test_same_origin_refuses_paths_a_client_or_proxy_could_normalize(path):
    assert not same_origin(f"https://jira.example.com{path}", ["https://jira.example.com/jira"])


def test_same_origin_still_accepts_escaped_file_names():
    assert same_origin(
        "https://jira.example.com/jira/secure/attachment/1/my%20file%20100%25.xlsx", ["https://jira.example.com/jira"]
    )


def test_same_host_ignores_the_path_but_not_the_host():
    assert same_host("https://jira.example.com/anything/else", ["https://jira.example.com/jira"])
    assert not same_host("https://jira.example.com.evil.net/x", ["https://jira.example.com/jira"])
    assert not same_host("http://jira.example.com/x", ["https://jira.example.com/jira"])
