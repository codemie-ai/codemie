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

"""C127 addressing: one E4 ``git.rewrites`` entry per git integration of the session (EPMCDME-17376)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from codemie.clients.codeminions_contract import contract as contract_module
from codemie.configs import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.rest_api.security.user import User
from codemie.service.codeminions.sessions import git_integrations
from codemie.service.codeminions.sessions.egress import (
    GIT_EXTRA_HEADER,
    GitIntegration,
    egress_from_config,
    git_rewrites,
    integration_target,
    start_egress,
)
from codemie.service.codeminions.sessions.git_integrations import _ordered_ids, session_git_integrations
from codemie.service.integration_gateway.public_hosts import PublicHostGroups
from codemie_tools.base.models import CredentialTypes
from tests.codemie.service.codeminions.channel.fake_host import FakeRouter
from tests.codemie.service.codeminions.conftest import GATEWAY_BASE

PINNED_RUNTIME = "38ab3b8"
SETTINGS = "codemie.service.codeminions.assistant_settings"
_PIN = Path(contract_module.__file__).with_name("PIN")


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

    monkeypatch.setattr(git_integrations, "_read", read)
    return rows, queried


def test_the_contract_is_pinned_to_the_runtime_the_rewrites_are_checked_against() -> None:
    assert PINNED_RUNTIME in _PIN.read_text().splitlines()[0]


def test_a_rewrite_points_the_host_at_its_gateway_address_with_the_placeholder_bearer() -> None:
    (rewrite,) = git_rewrites(f"{GATEWAY_BASE}/", [GitIntegration("set-1", "https", "gitlab.example.com", 443)])

    target = f"{GATEWAY_BASE}/i/gitlab.example.com/"
    assert integration_target(GATEWAY_BASE, "https", "gitlab.example.com", 443) == target
    assert rewrite == {
        "integration": "set-1",
        "url": target,
        "instead_of": "https://gitlab.example.com/",
        "extra_header": {"url": target, "value": "Authorization: Bearer placeholder"},
    }
    assert GIT_EXTRA_HEADER == "Authorization: Bearer placeholder"


def test_two_settings_on_one_host_give_one_rewrite_naming_the_first() -> None:
    rewrites = git_rewrites(
        GATEWAY_BASE,
        [
            GitIntegration("first", "https", "gitlab.com", 443),
            GitIntegration("second", "https", "gitlab.com", 443),
            GitIntegration("other", "https", "git.corp", 8443),
        ],
    )

    assert [(r["integration"], r["url"], r["instead_of"]) for r in rewrites] == [
        ("first", f"{GATEWAY_BASE}/i/gitlab.com/", "https://gitlab.com/"),
        ("other", f"{GATEWAY_BASE}/i/git.corp:8443/", "https://git.corp:8443/"),
    ]


def test_a_non_default_port_is_kept_in_both_url_and_instead_of() -> None:
    (rewrite,) = git_rewrites(GATEWAY_BASE, [GitIntegration("p", "http", "git.corp", 8443)])

    assert rewrite["url"] == f"{GATEWAY_BASE}/i/git.corp:8443/"
    assert rewrite["instead_of"] == "http://git.corp:8443/"
    assert rewrite["extra_header"]["url"] == rewrite["url"]


def test_egress_with_git_rewrites_is_valid_against_the_pinned_runtime_schema() -> None:
    git = [
        GitIntegration("set-1", "https", "gitlab.example.com", 443),
        GitIntegration("set-2", "https", "git.corp.example", 8443),
        GitIntegration("set-3", "https", "gitlab.example.com", 443),
    ]
    egress = egress_from_config(git)

    assert [r["integration"] for r in egress["git"]["rewrites"]] == ["set-1", "set-2"]
    assert egress["mirrors"] == []
    contract_module.load(contract_module.current()).validate_settings(egress)
    FakeRouter().client().check_message("m-1", "session.start", {"egress": egress}, version=contract_module.current())


def test_a_rewrite_the_pinned_schema_refuses_is_caught() -> None:
    egress = start_egress(
        GATEWAY_BASE, "https://llm.example.com", [GitIntegration("set-1", "https", "h.example@x", 443)]
    )

    with pytest.raises(contract_module.ValidationError):
        contract_module.load(contract_module.current()).validate_settings(egress)


def test_ids_of_both_phases_are_read_once_shared_ids_first() -> None:
    assert _ordered_ids({"setup": ["a", "b"], "work": ["c", "b", "a", ""]}) == ["a", "b", "c"]
    assert _ordered_ids({"setup": ["a"], "work": ["b", "a"]}) == ["a", "b"]
    assert _ordered_ids({"setup": ["x"], "work": ["y", "z"]}) == ["x", "y", "z"]
    assert _ordered_ids(None) == []


def test_only_usable_git_integrations_of_the_owner_get_a_rewrite(stored) -> None:
    rows, _ = stored
    rows["g1"] = _setting("g1", "https://GitLab.Example.com/gl")
    rows["g2"] = _setting("g2", "https://gitlab.other.example:8443")
    rows["jira"] = _setting("jira", "https://jira.example.com", ctype=CredentialTypes.JIRA)
    # A GitHub URL builds a GitHub Api (its PAT held, as GithubConfig requires one), so it is rewritten too.
    rows["hub"] = _setting("hub", "https://github.com", token="stored")
    # A GitLab URL builds a GitLab Api whatever its stored auth_type: the gateway serves it, so it is rewritten too.
    rows["app"] = _setting("app", "https://gitlab.example.com", auth_type="github_app")
    rows["foreign"] = _setting("foreign", "https://gitlab.foreign.example", user="u2")
    rows["proj"] = _setting("proj", "https://gitlab.proj.example", user="u2", project="p1")

    found = session_git_integrations(
        "u1", "p1", {"setup": ["g1", "missing", "jira"], "work": ["g2", "hub", "app", "foreign", "proj"]}
    )

    assert found == [
        GitIntegration("g1", "https", "gitlab.example.com", 443),
        GitIntegration("g2", "https", "gitlab.other.example", 8443),
        GitIntegration("hub", "https", "github.com", 443),
        GitIntegration("app", "https", "gitlab.example.com", 443),
        GitIntegration("proj", "https", "gitlab.proj.example", 443),
    ]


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


def test_settings_the_gateway_never_serves_claim_no_address_and_get_no_rewrite(stored) -> None:
    """CR-002/CR-004: a GitHub App, a Jira 3LO and a Jira Cloud setting without a username are never served by the
    gateway, so they neither clash with a PAT setting on their host nor get a git rewrite."""
    rows, _ = stored
    rows.update(_unserved_rows())

    found = session_git_integrations("u1", "p1", {"setup": list(rows), "work": []})

    assert found == [GitIntegration("hub", "https", "github.com", 443)]


def test_the_save_check_ignores_settings_the_gateway_never_serves() -> None:
    from codemie.service.codeminions.assistant_settings import check_gateway_prefixes

    check_gateway_prefixes(_unserved_rows().values())


def test_the_save_check_still_refuses_two_served_settings_at_one_address() -> None:
    from codemie.service.codeminions.assistant_settings import check_gateway_prefixes

    rows = _unserved_rows()
    rows["hub-two"] = _setting("hub-two", "https://github.com/two", token="stored")

    with pytest.raises(ExtendedHTTPException):
        check_gateway_prefixes(rows.values())


def test_a_project_setting_the_user_cannot_read_gets_no_rewrite(stored, monkeypatch: pytest.MonkeyPatch) -> None:
    """The resolver's access check, not the scope rule alone: the session's project matches, `Ability` READ fails."""
    rows, _ = stored
    rows["proj"] = _setting("proj", "https://gitlab.proj.example", user="u2", project="p1")
    rows["own"] = _setting("own", "https://gitlab.own.example")
    monkeypatch.setattr(
        git_integrations,
        "_read",
        lambda ids, user_id: ({sid: rows[sid] for sid in ids}, User(id=user_id, username=user_id, project_names=[])),
    )

    found = session_git_integrations("u1", "p1", {"setup": ["proj"], "work": ["own"]})

    assert found == [GitIntegration("own", "https", "gitlab.own.example", 443)]


def test_a_session_whose_user_is_not_found_gets_no_rewrite(stored, monkeypatch: pytest.MonkeyPatch) -> None:
    rows, _ = stored
    rows["own"] = _setting("own", "https://gitlab.own.example")
    monkeypatch.setattr(git_integrations, "_read", lambda ids, user_id: ({sid: rows[sid] for sid in ids}, None))

    assert session_git_integrations("u1", None, {"setup": ["own"], "work": []}) == []


def _start_refusal(call) -> ExtendedHTTPException:
    with pytest.raises(ExtendedHTTPException) as exc_info:
        call()
    assert exc_info.value.code == 422
    return exc_info.value


def test_start_refuses_two_settings_of_different_phases_at_one_address(stored) -> None:
    rows, queried = stored
    rows["setup-only"] = _setting("setup-only", "https://gitlab.example.com", alias="gitlab-a")
    rows["work-only"] = _setting("work-only", "https://gitlab.example.com/", alias="gitlab-b")

    error = _start_refusal(
        lambda: session_git_integrations("u1", None, {"setup": ["setup-only"], "work": ["work-only"]})
    )

    assert error.message == (
        "Integration settings 'gitlab-a' and 'gitlab-b' share the gateway address 'gitlab.example.com/'"
    )
    assert len(queried) == 1


def test_start_refuses_two_github_organisations_naming_the_shared_api_address(stored) -> None:
    rows, _ = stored
    # A GitHub PAT row holds its token (stored encrypted): the prefix check builds the Api without reading it.
    rows["gh-acme"] = _setting("gh-acme", "https://github.com/acme", provider="github", token="stored")
    rows["gh-other"] = _setting(
        "gh-other", "https://github.com/other", alias="github-other", provider="github", token="stored"
    )

    error = _start_refusal(lambda: session_git_integrations("u1", None, {"setup": ["gh-acme"], "work": ["gh-other"]}))

    # `gh-acme` has no alias, so it is named by id.
    assert error.message == (
        "Integration settings 'gh-acme' and 'github-other' share the gateway address 'api.github.com/'"
    )


def test_start_keeps_an_integration_under_a_public_host_and_logs_it(stored) -> None:
    """The public host wins its whole host at the gateway; the start is not refused, the setting is logged."""
    rows, _ = stored
    rows["jira"] = _setting("jira", "https://jira.reserved.example/jira", ctype=CredentialTypes.JIRA, alias="team-jira")
    groups = PublicHostGroups.of([("reserved", ["jira.reserved.example"])])

    with (
        patch(f"{SETTINGS}.customer_public_hosts", return_value=groups) as read,
        patch(f"{SETTINGS}.logger") as logger,
    ):
        session_git_integrations("u1", None, {"setup": [], "work": ["jira"]})

    read.assert_called_once()
    [call] = logger.warning.call_args_list
    assert "setting=jira host=jira.reserved.example" in call.args[0]


def test_one_setting_in_both_phases_is_no_clash(stored) -> None:
    rows, _ = stored
    rows["both"] = _setting("both", "https://gitlab.example.com/")

    found = session_git_integrations("u1", None, {"setup": ["both"], "work": ["both"]})

    assert found == [GitIntegration("both", "https", "gitlab.example.com", 443)]
    assert len(git_rewrites(GATEWAY_BASE, found)) == 1


def test_settings_under_different_base_paths_of_one_host_share_one_rewrite_at_the_host(stored) -> None:
    rows, _ = stored
    rows["a"] = _setting("a", "https://gitlab.com/a")
    rows["b"] = _setting("b", "https://gitlab.com/b")

    found = session_git_integrations("u1", None, {"setup": ["a"], "work": ["b"]})
    (rewrite,) = git_rewrites(GATEWAY_BASE, found)

    assert rewrite["integration"] == "a"
    assert rewrite["url"] == f"{GATEWAY_BASE}/i/gitlab.com/"
    assert rewrite["instead_of"] == "https://gitlab.com/"


def test_a_gitlab_under_a_base_path_is_rewritten_at_its_host(stored) -> None:
    rows, _ = stored
    rows["stand"] = _setting("stand", "http://gitlab.gitlab.svc.cluster.local/gitlab")

    (found,) = session_git_integrations("u1", None, {"setup": ["stand"], "work": ["stand"]})
    (rewrite,) = git_rewrites(GATEWAY_BASE, [found])

    assert rewrite["instead_of"] == "http://gitlab.gitlab.svc.cluster.local/"
    assert rewrite["url"] == f"{GATEWAY_BASE}/i/gitlab.gitlab.svc.cluster.local/"


def test_a_github_setting_is_rewritten_to_its_gateway_route_without_the_token(stored) -> None:
    rows, _ = stored
    rows["gh"] = _setting("gh", "https://github.com/acme", provider="github", token="ghp_secret")

    (found,) = session_git_integrations("u1", None, {"setup": ["gh"], "work": ["gh"]})
    (rewrite,) = git_rewrites(GATEWAY_BASE, [found])

    assert found == GitIntegration("gh", "https", "github.com", 443)
    assert rewrite["instead_of"] == "https://github.com/"
    assert rewrite["url"] == f"{GATEWAY_BASE}/i/github.com/"
    assert rewrite["extra_header"]["value"] == "Authorization: Bearer placeholder"
    assert "ghp_secret" not in str(rewrite)


def test_a_session_without_settings_reads_nothing(stored) -> None:
    _, queried = stored

    assert session_git_integrations("u1", None, None) == []
    assert session_git_integrations("u1", None, {"setup": [], "work": []}) == []
    assert queried == [[], []]
