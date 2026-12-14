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

"""The session start's prefix-conflict check (``check_session_prefixes``) on the session's settings (EPMCDME-18543)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions import settings_prefixes
from codemie.service.codeminions.sessions.settings_prefixes import _ordered_ids, check_session_prefixes
from codemie.service.integration_gateway.public_hosts import PublicHostGroups
from codemie_tools.base.models import CredentialTypes

SETTINGS = "codemie.service.codeminions.assistant_settings"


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


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch):
    """The settings table and the session user (u1, member of p1): the resolver's access check filters the rows."""
    rows: dict[str, Settings] = {}
    queried: list[list[str]] = []
    monkeypatch.setattr(config, "ENV", "dev")  # ENV=local makes every user an admin

    def read(ids, user_id: str) -> tuple[dict[str, Settings], User | None]:
        queried.append(list(ids))
        user = User(id=user_id, username=user_id, project_names=["p1"]) if ids else None
        return {sid: row for sid, row in rows.items() if sid in ids}, user

    monkeypatch.setattr(settings_prefixes, "_read", read)
    return rows, queried


def test_ids_of_both_phases_are_read_once_shared_ids_first() -> None:
    assert _ordered_ids({"setup": ["a", "b"], "work": ["c", "b", "a", ""]}) == ["a", "b", "c"]
    assert _ordered_ids({"setup": ["a"], "work": ["b", "a"]}) == ["a", "b"]
    assert _ordered_ids({"setup": ["x"], "work": ["y", "z"]}) == ["x", "y", "z"]
    assert _ordered_ids(None) == []


def _start_refusal(call) -> ExtendedHTTPException:
    with pytest.raises(ExtendedHTTPException) as exc_info:
        call()
    assert exc_info.value.code == 422
    return exc_info.value


def test_two_settings_of_different_phases_at_one_address_are_refused(stored) -> None:
    rows, queried = stored
    rows["setup-only"] = _setting("setup-only", "https://gitlab.example.com", alias="gitlab-a")
    rows["work-only"] = _setting("work-only", "https://gitlab.example.com/", alias="gitlab-b")

    error = _start_refusal(lambda: check_session_prefixes("u1", None, {"setup": ["setup-only"], "work": ["work-only"]}))

    assert error.message == (
        "Integration settings 'gitlab-a' and 'gitlab-b' share the gateway address 'gitlab.example.com/'"
    )
    assert len(queried) == 1


def test_two_github_organisations_naming_the_shared_api_address_are_refused(stored) -> None:
    rows, _ = stored
    # A GitHub PAT row holds its token (stored encrypted): the prefix check builds the Api without reading it.
    rows["gh-acme"] = _setting("gh-acme", "https://github.com/acme", provider="github", token="stored")
    rows["gh-other"] = _setting(
        "gh-other", "https://github.com/other", alias="github-other", provider="github", token="stored"
    )

    error = _start_refusal(lambda: check_session_prefixes("u1", None, {"setup": ["gh-acme"], "work": ["gh-other"]}))

    # `gh-acme` has no alias, so it is named by id.
    assert error.message == (
        "Integration settings 'gh-acme' and 'github-other' share the gateway address 'api.github.com/'"
    )


def test_settings_the_gateway_never_serves_do_not_conflict(stored) -> None:
    """CR-002/CR-004: a GitHub App, a Jira 3LO and a Jira Cloud setting without a username are never served by the
    gateway, so a PAT setting on their host is no conflict."""
    rows, _ = stored
    rows["hub"] = _setting("hub", "https://github.com/acme", token="stored")
    rows["hub-app"] = _setting(
        "hub-app", "https://github.com/other", app_id="1", private_key="enc:key", auth_type="github_app"
    )
    rows["jira-3lo"] = _setting(
        "jira-3lo", "https://acme.atlassian.example", ctype=CredentialTypes.JIRA, auth_type="oauth"
    )

    check_session_prefixes("u1", "p1", {"setup": list(rows), "work": []})


def test_a_setting_the_user_cannot_read_is_skipped_in_the_conflict_check(stored, monkeypatch) -> None:
    """The resolver's access check, not the scope rule alone: the session's project matches, `Ability` READ fails.
    The unreadable setting shares the address of a readable one and is skipped, so no 422."""
    rows, _ = stored
    rows["proj"] = _setting("proj", "https://gitlab.example.com", user="u2", project="p1")
    rows["own"] = _setting("own", "https://gitlab.example.com/")
    monkeypatch.setattr(
        settings_prefixes,
        "_read",
        lambda ids, user_id: ({sid: rows[sid] for sid in ids}, User(id=user_id, username=user_id, project_names=[])),
    )

    check_session_prefixes("u1", "p1", {"setup": ["proj"], "work": ["own"]})


def test_a_session_whose_user_is_not_found_has_no_conflict(stored, monkeypatch) -> None:
    rows, _ = stored
    rows["a"] = _setting("a", "https://gitlab.example.com")
    rows["b"] = _setting("b", "https://gitlab.example.com/")
    monkeypatch.setattr(settings_prefixes, "_read", lambda ids, user_id: ({sid: rows[sid] for sid in ids}, None))

    check_session_prefixes("u1", None, {"setup": ["a"], "work": ["b"]})


def test_an_integration_under_a_public_host_is_kept_and_logged(stored) -> None:
    """The public host wins its whole host at the gateway; the start is not refused, the setting is logged."""
    rows, _ = stored
    rows["jira"] = _setting("jira", "https://jira.reserved.example/jira", ctype=CredentialTypes.JIRA, alias="team-jira")
    groups = PublicHostGroups.of([("reserved", ["jira.reserved.example"])])

    with (
        patch(f"{SETTINGS}.customer_public_hosts", return_value=groups) as read,
        patch(f"{SETTINGS}.logger") as logger,
    ):
        check_session_prefixes("u1", None, {"setup": [], "work": ["jira"]})

    read.assert_called_once()
    [call] = logger.warning.call_args_list
    assert "setting=jira host=jira.reserved.example" in call.args[0]


def test_one_setting_in_both_phases_is_checked_once_and_never_conflicts_with_itself(stored) -> None:
    rows, _ = stored
    rows["both"] = _setting("both", "https://gitlab.example.com/")

    check_session_prefixes("u1", None, {"setup": ["both"], "work": ["both"]})


def test_a_session_without_settings_reads_nothing(stored) -> None:
    _, queried = stored

    check_session_prefixes("u1", None, None)
    check_session_prefixes("u1", None, {"setup": [], "work": []})

    assert queried == [[], []]
