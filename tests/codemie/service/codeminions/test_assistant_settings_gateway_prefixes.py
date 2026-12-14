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

"""The save-time gateway prefix check (``check_gateway_prefixes``) for CodeMinion settings (CR-001, EPMCDME-17376)."""

from __future__ import annotations

from typing import Any

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service.codeminions.assistant_settings import check_gateway_prefixes
from codemie_tools.base.models import CredentialTypes


def _setting(
    sid: str,
    url: str,
    *,
    ctype: CredentialTypes = CredentialTypes.GIT,
    user: str = "u1",
    project: str | None = None,
    alias: str | None = None,
    **extra: Any,
) -> Settings:
    row = Settings(
        id=sid,
        alias=alias,
        user_id=user,
        project_name=project or "",
        setting_type=SettingType.PROJECT if project else SettingType.USER,
        credential_type=ctype,
        credential_values=[],
    )
    row.credential_values = [CredentialValues.model_construct(key="url", value=url)] + [
        CredentialValues.model_construct(key=key, value=value) for key, value in extra.items()
    ]
    return row


def _unserved_rows() -> dict[str, Settings]:
    """A PAT setting per host next to the settings the gateway never serves on that same host."""
    jira = "https://acme.atlassian.example"
    return {
        "hub": _setting("hub", "https://github.com/acme", token="stored"),
        "hub-app": _setting(
            "hub-app", "https://github.com/other", app_id="1", private_key="enc:key", auth_type="github_app"
        ),
        "jira-pat": _setting(
            "jira-pat", jira, ctype=CredentialTypes.JIRA, cloud=True, username="u@example.com", token="stored"
        ),
        "jira-3lo": _setting("jira-3lo", jira, ctype=CredentialTypes.JIRA, auth_type="oauth"),
        "jira-no-user": _setting("jira-no-user", jira, ctype=CredentialTypes.JIRA, cloud=True, token="stored"),
    }


def test_the_save_check_ignores_settings_the_gateway_never_serves() -> None:
    """The unserved-row filter of `check_gateway_prefixes`: the rows the gateway never serves have no address, so the
    served PAT settings next to them on the same hosts are no conflict."""
    check_gateway_prefixes(_unserved_rows().values())


def test_the_save_check_still_refuses_two_served_settings_at_one_address() -> None:
    rows = [
        _setting("setup-only", "https://gitlab.example.com", alias="gitlab-a"),
        _setting("work-only", "https://gitlab.example.com/", alias="gitlab-b"),
    ]

    with pytest.raises(ExtendedHTTPException) as exc_info:
        check_gateway_prefixes(rows)

    assert exc_info.value.code == 422
    assert exc_info.value.message == (
        "Integration settings 'gitlab-a' and 'gitlab-b' share the gateway address 'gitlab.example.com/'"
    )
