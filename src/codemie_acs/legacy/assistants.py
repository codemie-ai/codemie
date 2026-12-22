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

from __future__ import annotations

from codemie.rest_api.security.user import User
from codemie.service.assistant.list_access import assistant_access_condition, assistant_named_grant_condition
from codemie_acs.service.decision import PAGE_ALIAS, ROW_ATTRIBUTE, ListAccess


def list_access(user: User) -> ListAccess:
    return ListAccess(
        filter=assistant_access_condition(user),
        path_term=assistant_named_grant_condition(user),
        verbs=None,
        params={},
        page_alias=PAGE_ALIAS,
        row_attribute=ROW_ATTRIBUTE,
        external_user_limit=True,
    )
