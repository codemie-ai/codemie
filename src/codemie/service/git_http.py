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

"""Git smart-HTTP rules; the implementation lives in the pure integration core, re-exported for callers."""

from codemie_integrations.rules.git_http import (
    DEFAULT_GIT_USERNAME,
    GIT_RECEIVE_PACK,
    GIT_UPLOAD_PACK,
    GITHUB_APP_GIT_USERNAME,
    SmartHttpOperation,
    basic_auth_extra_header,
    clone_url_with_credentials,
    git_username,
    smart_http_operation,
)

__all__ = [
    "DEFAULT_GIT_USERNAME",
    "GITHUB_APP_GIT_USERNAME",
    "GIT_RECEIVE_PACK",
    "GIT_UPLOAD_PACK",
    "SmartHttpOperation",
    "basic_auth_extra_header",
    "clone_url_with_credentials",
    "git_username",
    "smart_http_operation",
]
