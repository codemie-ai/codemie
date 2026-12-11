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


"""The one rule for how an approval's integration is shown: the owner's alias of the setting, else the setting id."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any


def setting_aliases(setting_ids: Collection[str]) -> dict[str, str | None]:
    """The alias of each existing setting among ``setting_ids``, in one query."""
    from sqlmodel import select  # noqa: PLC0415 - keeps the settings model lazy

    from codemie.clients.postgres import get_session  # noqa: PLC0415
    from codemie.rest_api.models.settings import Settings  # noqa: PLC0415

    if not setting_ids:
        return {}
    with get_session() as db:
        rows = db.exec(select(Settings.id, Settings.alias).where(Settings.id.in_(list(setting_ids)))).all()
    return dict(rows)


def integration_id(scope: Mapping[str, Any]) -> str | None:
    """The setting id the scope names, None when it names none (no string ``integration``)."""
    setting_id = scope.get("integration")
    return setting_id if isinstance(setting_id, str) and setting_id else None


def integration_name(scope: Mapping[str, Any], aliases: Mapping[str, str | None]) -> str | None:
    """The owner's alias of the scope's setting, else the setting id; None when the scope names none."""
    setting_id = integration_id(scope)
    if setting_id is None:
        return None
    return aliases.get(setting_id) or setting_id
