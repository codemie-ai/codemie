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


"""Resolution of the chat request's context_override into READ-checked datasource rows."""

from codemie.core.ability import Ability, Action
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.index import IndexInfo
from codemie.rest_api.security.user import User


def resolve_context_override(ids: list[str], user: User) -> list[IndexInfo]:
    """Resolve datasource ids to READ-checked IndexInfo rows, deduped in first-seen order.

    Unknown and unreadable ids produce the same 422 so existence is not leaked.
    """
    ability = Ability(user)
    resolved: list[IndexInfo] = []
    for index_id in dict.fromkeys(ids):
        index = IndexInfo.find_by_id(index_id)
        if index is None or not ability.can(Action.READ, index):
            raise ExtendedHTTPException(code=422, message=f"Invalid datasource: {index_id}")
        resolved.append(index)
    return resolved
