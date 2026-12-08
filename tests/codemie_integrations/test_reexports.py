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

"""The old module paths re-export the integration core's shared rules: same objects, not copies."""

from codemie.core import tool_confirmation_policy
from codemie.service import git_http
from codemie_integrations.rules import git_http as core_git_http
from codemie_integrations.rules import github_urls, http_methods
from codemie_tools.git.github import urls


def test_http_method_rules_are_the_core_objects():
    assert tool_confirmation_policy.SAFE_HTTP_METHODS is http_methods.SAFE_HTTP_METHODS
    assert tool_confirmation_policy.http_method_is_safe is http_methods.http_method_is_safe


def test_git_http_rules_are_the_core_objects():
    assert git_http.smart_http_operation is core_git_http.smart_http_operation
    assert git_http.git_username is core_git_http.git_username
    assert git_http.clone_url_with_credentials is core_git_http.clone_url_with_credentials
    assert git_http.basic_auth_extra_header is core_git_http.basic_auth_extra_header


def test_github_url_rule_is_the_core_object():
    assert urls.github_api_base_url is github_urls.github_api_base_url
