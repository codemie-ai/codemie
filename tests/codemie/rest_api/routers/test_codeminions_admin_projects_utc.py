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

"""The enablement timestamp leaves the API as UTC with a ``Z``; the user 503 hides the setting names."""

from datetime import datetime

from codemie.rest_api.routers.codeminions_admin_projects import AdminProjectEnablement
from codemie.service.codeminions_chat.http_errors import http_error as _http_error
from codemie.service.codeminions.sessions.errors import CodeMinionsUnavailable


def test_naive_updated_at_is_serialised_with_z():
    row = AdminProjectEnablement(project="p", enabled=True, updated_by="u", updated_at=datetime(2026, 1, 2, 3, 4, 5))

    assert row.model_dump(mode="json")["updated_at"] == "2026-01-02T03:04:05Z"


def test_user_503_message_has_no_setting_names():
    error = _http_error(
        CodeMinionsUnavailable("CodeMinions egress is not configured: CODEMINIONS_GATEWAY_BASE_URL unset")
    )

    assert error.code == 503
    assert error.message == "CodeMinions is not available right now"
