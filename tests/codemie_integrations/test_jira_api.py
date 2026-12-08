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

"""The flags ``JiraApi`` exposes to the adapters (the legacy ``jira``/``jira-cloud`` name, the 3LO rule)."""

from __future__ import annotations

import pytest

from codemie_integrations.apis.jira import JiraApi
from codemie_integrations.config import JiraConfig
from codemie_integrations.registry import api_for


@pytest.mark.parametrize(("cloud", "expected"), [(True, True), (False, False), (None, False)])
def test_cloud_flag_follows_the_config(cloud, expected):
    api = api_for(JiraConfig(url="https://jira.example.com", token="t", cloud=cloud))

    assert isinstance(api, JiraApi)
    assert api.cloud is expected


@pytest.mark.parametrize(("auth_type", "expected"), [("oauth", True), ("pat", False)])
def test_oauth_flag_follows_the_auth_type(auth_type, expected):
    api = api_for(JiraConfig(url="https://acme.atlassian.net", token="t", cloud=True, auth_type=auth_type))

    assert isinstance(api, JiraApi)
    assert api.oauth is expected
