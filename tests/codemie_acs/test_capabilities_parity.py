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

from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, text

from codemie.configs import config
from codemie.configs.customer_config import CustomerConfig
from codemie.configs.provisioning_clients_config import ProvisioningClientsConfig
from codemie.rest_api.main import app
from codemie.rest_api.routers import user_settings
from codemie.rest_api.security.user import User
from codemie.service.usage_attribution import handler as usage_handler
from codemie.service.usage_attribution.settings import DefaultSettings
from codemie_acs.models import acs_role_permission
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import native
from codemie_acs.service.registry.roles import (
    ADMIN,
    BASELINE,
    DEFAULT_MEMBER,
    LEGACY_AUDITOR,
    MAINTAINER,
    PROJECT_ADMIN,
)
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.vocabulary import RolePermissionSource
from tests.codemie_acs.acs_rows import add_assignment, add_lifetime, add_project_name, add_subject
from tests.codemie_acs.capture import set_mode
from tests.codemie_acs.login import as_user

PATH = "/v1/acs/capabilities"
USER_ID = "reader"
ALPHA = "alpha"
BETA = "beta"
MCP_COMPONENT = "mcpCustomServersDisabled"
AUTHOR_MCP = ("assistant:author-mcp", "workflow:author-mcp", "skill:author-mcp")
CREATE_LLM_KEY = "personal-integration:create-llm-key"
TUNE = "usage-attribution:tune"
TUNING_ROLE_CODES = {"admin": [ADMIN, MAINTAINER], "maintainer": [MAINTAINER], "auditor": [LEGACY_AUDITOR]}
CHECK_FAILED = {"error": {"message": "Access check failed", "details": None, "help": None}}
INTERNAL_ERROR = "An internal error occurred. Please contact support."


@dataclass
class SettingsState:
    mcp_disabled: bool
    personal_litellm: bool
    tuning: dict[str, Any] | None

    def tuned_roles(self) -> list[str]:
        if not self.tuning or not self.tuning.get("enabled"):
            return []
        return [role for name in self.tuning["roles"] if name in TUNING_ROLE_CODES for role in TUNING_ROLE_CODES[name]]

    def default_member_codes(self) -> list[str]:
        return [
            *([] if self.mcp_disabled else AUTHOR_MCP),
            *([CREATE_LLM_KEY] if self.personal_litellm else []),
        ]


ALL_ON = SettingsState(
    mcp_disabled=False, personal_litellm=True, tuning={"enabled": True, "roles": ["admin", "auditor"]}
)
ALL_OFF = SettingsState(mcp_disabled=True, personal_litellm=False, tuning=None)
STATES = {"settings-on": ALL_ON, "settings-off": ALL_OFF}


@dataclass(frozen=True)
class StoredUser:
    is_admin: bool = False
    is_maintainer: bool = False
    is_auditor: bool = False
    admin_project_names: list[str] = field(default_factory=list)
    request_is_admin: bool | None = None

    def request_user(self) -> User:
        user = User(
            id=USER_ID,
            username=USER_ID,
            name="Reader",
            is_admin=self.is_admin,
            is_maintainer=self.is_maintainer,
            is_auditor=self.is_auditor,
            admin_project_names=self.admin_project_names,
        )
        if self.request_is_admin is not None:
            user.is_admin = self.request_is_admin
        return user

    def platform_roles(self) -> list[str]:
        flags = ((self.is_admin, ADMIN), (self.is_maintainer, MAINTAINER), (self.is_auditor, LEGACY_AUDITOR))
        return [role for flag, role in flags if flag]


USERS: dict[str, StoredUser] = {
    "regular": StoredUser(),
    "admin": StoredUser(is_admin=True),
    "maintainer-with-admin": StoredUser(is_maintainer=True),
    "maintainer-without-admin": StoredUser(is_maintainer=True, request_is_admin=False),
    "legacy-auditor": StoredUser(is_auditor=True),
    "project-admin-of-two": StoredUser(admin_project_names=[BETA, ALPHA]),
}


@pytest.fixture
def settings(monkeypatch):
    def apply(state: SettingsState) -> None:
        def enabled(_config, component_id: str) -> bool:
            if component_id == MCP_COMPONENT:
                return state.mcp_disabled
            return state.personal_litellm and component_id == f"features:{user_settings.PERSONAL_LITELLM_FEATURE}"

        values = {} if state.tuning is None else {"tuning": state.tuning}
        monkeypatch.setattr(CustomerConfig, "is_component_enabled", enabled)
        monkeypatch.setattr(
            usage_handler, "load_defaults", lambda: DefaultSettings(values=values, defaults_hash="test")
        )
        monkeypatch.setattr(config, "IDP_SYNC_SERVICE_ACCOUNT_USERNAME", "")
        monkeypatch.setattr(
            "codemie.configs.provisioning_clients_config.provisioning_clients_config",
            ProvisioningClientsConfig(clients=[]),
        )

    return apply


def _translated_rows(sync_engine, rows: dict[str, list[str]]) -> None:
    with sync_engine.begin() as connection:
        for role_code, permission_codes in rows.items():
            for permission_code in permission_codes:
                connection.execute(
                    insert(acs_role_permission).values(
                        role_code=role_code, permission_code=permission_code, source=RolePermissionSource.TRANSLATED
                    )
                )


def _enforce_world(sync_engine, stored: StoredUser, state: SettingsState) -> None:
    sync(SHIPPED_REGISTRY)
    add_subject(sync_engine, USER_ID)
    for role in (BASELINE, DEFAULT_MEMBER, *stored.platform_roles()):
        add_assignment(sync_engine, USER_ID, role)
    for name in stored.admin_project_names:
        project_key = add_lifetime(sync_engine, [])
        add_project_name(sync_engine, project_key, name)
        add_assignment(sync_engine, USER_ID, PROJECT_ADMIN, project_key)
    rows = {DEFAULT_MEMBER: state.default_member_codes()}
    for role_code in state.tuned_roles():
        rows[role_code] = [TUNE]
    _translated_rows(sync_engine, rows)
    set_mode(sync_engine, AcsMode.ENFORCE)


def _read(user: User, project: str | None) -> dict:
    with as_user(user):
        response = TestClient(app).get(PATH, params={} if project is None else {"project": project})
    assert response.status_code == 200
    return response.json()


def _tuned(user: User, state: SettingsState) -> bool:
    held = {
        role
        for flag, role in ((user.is_admin, ADMIN), (user.is_maintainer, MAINTAINER), (user.is_auditor, LEGACY_AUDITOR))
        if flag
    }
    return bool(held & set(state.tuned_roles()))


@pytest.mark.parametrize("state", STATES.values(), ids=STATES.keys())
@pytest.mark.parametrize("stored", USERS.values(), ids=USERS.keys())
def test_legacy_and_enforce_hold_the_same_permissions(stored, state, sync_engine, settings):
    user = stored.request_user()
    settings(state)
    projects = [None, ALPHA, "missing"]

    set_mode(sync_engine, AcsMode.LEGACY)
    legacy = [_read(user, project) for project in projects]
    _enforce_world(sync_engine, stored, state)
    enforced = [_read(user, project) for project in projects]

    for before, after in zip(legacy, enforced, strict=True):
        assert (before["mode"], after["mode"]) == ("legacy", "enforce")
        assert before["project"] == after["project"]
        assert before["permissions"] == after["permissions"]
        assert before["scoped_permissions"] == after["scoped_permissions"]
    held = set(legacy[0]["permissions"])
    assert (set(AUTHOR_MCP) <= held) is (not state.mcp_disabled)
    assert CREATE_LLM_KEY in held or not state.personal_litellm
    assert (TUNE in held) is _tuned(user, state)
    assert bool(legacy[0]["scoped_permissions"]) is bool(user.admin_project_names)


def _failing_customer_config(monkeypatch) -> None:
    def broken(_config, component_id: str) -> bool:
        raise RuntimeError("customer config gone")

    monkeypatch.setattr(CustomerConfig, "is_component_enabled", broken)


def _failing_statement(monkeypatch) -> None:
    monkeypatch.setattr(native, "effective_permissions", lambda: text("SELECT 1 FROM no_such_acs_table"))


def _failed_checks(captured_logs) -> list[str]:
    return [r.message for r in captured_logs if r.message.startswith("acs_check_failed:")]


def test_a_failing_customer_config_read_in_legacy_gives_the_host_internal_error(
    sync_engine, settings, captured_logs, monkeypatch
):
    settings(ALL_OFF)
    set_mode(sync_engine, AcsMode.LEGACY)
    _failing_customer_config(monkeypatch)

    assert not config.is_local
    with as_user(StoredUser().request_user()):
        response = TestClient(app, raise_server_exceptions=False).get(PATH)

    assert response.status_code == 500
    body = response.json()
    assert body != CHECK_FAILED
    assert body["error"]["message"] == INTERNAL_ERROR
    assert "Request ID" in body["error"]["details"]
    assert _failed_checks(captured_logs) == []


def test_a_failing_statement_in_enforce_gives_the_acs_envelope_and_the_log_line(
    sync_engine, settings, captured_logs, monkeypatch
):
    stored = StoredUser()
    settings(ALL_OFF)
    _enforce_world(sync_engine, stored, ALL_OFF)
    _failing_statement(monkeypatch)

    with as_user(stored.request_user()):
        response = TestClient(app, raise_server_exceptions=False).get(PATH)

    assert response.status_code == 500
    assert response.json() == CHECK_FAILED
    failures = _failed_checks(captured_logs)
    assert len(failures) == 1
    assert failures[0].startswith(f"acs_check_failed: site={PATH}")
