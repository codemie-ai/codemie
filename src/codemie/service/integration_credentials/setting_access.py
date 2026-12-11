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

"""Whether a principal may use a loaded integration setting: the scope rule, the principal's user and `Ability` READ.

One rule for the credential releaser and for saving an assistant that names settings; the credential type check
stays with the releaser.
"""

from __future__ import annotations

from sqlmodel import Session

from codemie.core.ability import Ability, Action
from codemie.rest_api.models.settings import ProjectSetting, Settings, SettingType, UserSetting
from codemie.rest_api.security.user import User
from codemie.service.integration_gateway.callers import Principal
from codemie.service.user.user_by_id_loader import load_user_by_id


def setting_access_cause(
    db: Session | None, setting: Settings, principal: Principal, user: User | None = None
) -> str | None:
    """Why the principal may not use `setting`: `out_of_scope`, `no_user` or `no_access`, else None.

    `user` is the principal's user when the caller already loaded it: then nothing is read (`Ability` READ on a setting
    holds no role that queries) and `db` may be None. Otherwise it is loaded here through `db` (with snapshot), which
    blocks; with neither the answer is `no_user`.
    """
    if not _in_scope(setting, principal):
        return "out_of_scope"
    if user is None and db is not None:
        user = load_user_by_id(db, principal.user_id).user
    if user is None:
        return "no_user"
    owned = ProjectSetting(setting) if setting.setting_type == SettingType.PROJECT else UserSetting(setting)
    if not Ability(user).can(Action.READ, owned):
        return "no_access"
    return None


def _in_scope(setting: Settings, principal: Principal) -> bool:
    """The scope rule: a PROJECT setting of `principal.project` (which must be set), else one owned by the user."""
    if setting.setting_type == SettingType.PROJECT:
        return bool(principal.project) and setting.project_name == principal.project
    return setting.user_id == principal.user_id
