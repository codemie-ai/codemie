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

import itertools

from dataclasses import replace
from typing import Any

import pytest
from fastapi import HTTPException

from codemie.configs import config
from codemie.configs.customer_config import CustomerConfig
from codemie.configs.provisioning_clients_config import (
    ProvisioningClient,
    ProvisioningClientsConfig,
    ProvisioningPermission,
)
from codemie.core.exceptions import ExtendedHTTPException, ValidationException
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.rest_api.routers import user_settings
from codemie.rest_api.security.user import User
from codemie.service.usage_attribution import handler as usage_handler
from codemie.service.mcp.access_control import MCPAccessControlService
from codemie.service.usage_attribution.settings import DefaultSettings, user_can_tune
from codemie_acs.legacy.adapter import LegacyAdapter
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade, registry
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import HeldPermissions
from codemie_acs.service.registry.roles import ACCESS_AUDITOR, ADMIN, DEFAULT_MEMBER, IDP_SYNC, PROJECT_ADMIN
from codemie_acs.service.registry.entries import RolePermissionEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from tests.codemie_acs.acs_rows import add_assignment, add_subject
from tests.codemie_acs.capture import mode_reads, set_mode, statements
from tests.codemie_acs.conftest import seed_shipped_registry

SITE = "/v1/acs/capabilities"
CLIENT_ID = "6f1c8f0e-7d1c-4c1e-9b0a-3f2a5b6c7d8e"
SYNC_USERNAME = "idp-sync-account"
MCP_COMPONENT = "mcpCustomServersDisabled"
AUTHOR_MCP = frozenset({"assistant:author-mcp", "workflow:author-mcp", "skill:author-mcp"})
TUNE = "usage-attribution:tune"
LLM_KEY = "personal-integration:create-llm-key"
PLATFORM_ONLY_CODE = "data-source:import"
BASELINE_CODE = "conversation:create"
MEMBER_CODE = "assistant:create"
AUDITOR_CODE = "leaderboard:read"
PROJECT_ADMIN_ONLY = sorted(
    {entry.permission_code for entry in SHIPPED_REGISTRY.role_permissions if entry.role_code == PROJECT_ADMIN}
    - {
        entry.permission_code
        for entry in SHIPPED_REGISTRY.role_permissions
        if entry.role_code in {"baseline", DEFAULT_MEMBER}
    }
)[0]


class Settings:
    def __init__(self) -> None:
        self.mcp_disabled = True
        self.personal_litellm = False
        self.tuning: Any = None

    def enabled(self, component_id: str) -> bool:
        if component_id == MCP_COMPONENT:
            return self.mcp_disabled
        return self.personal_litellm and component_id == f"features:{user_settings.PERSONAL_LITELLM_FEATURE}"

    def defaults(self) -> DefaultSettings:
        return DefaultSettings(values={} if self.tuning is None else {"tuning": self.tuning}, defaults_hash="test")


@pytest.fixture
def settings(monkeypatch):
    state = Settings()
    monkeypatch.setattr(
        CustomerConfig, "is_component_enabled", lambda _config, component_id: state.enabled(component_id)
    )
    monkeypatch.setattr(usage_handler, "load_defaults", state.defaults)
    monkeypatch.setattr(config, "IDP_SYNC_SERVICE_ACCOUNT_USERNAME", "")
    monkeypatch.setattr(
        "codemie.configs.provisioning_clients_config.provisioning_clients_config",
        ProvisioningClientsConfig(clients=[]),
    )
    return state


def make_user(user_id: str = "reader", **fields: Any) -> User:
    return User(id=user_id, username=user_id, name=user_id, **fields)


def read(user: User, project_name: str | None = None) -> HeldPermissions:
    return LegacyAdapter().held_permissions(make_context(user, "corr"), project_name)


def codes(user: User, project_name: str | None = None) -> frozenset[str]:
    return read(user, project_name).permissions


def register_client(monkeypatch, *permissions: ProvisioningPermission) -> None:
    client = ProvisioningClient(name="client", user_id=CLIENT_ID, permissions=frozenset(permissions))
    monkeypatch.setattr(
        "codemie.configs.provisioning_clients_config.provisioning_clients_config",
        ProvisioningClientsConfig(clients=[client]),
    )


def test_a_regular_user_holds_the_baseline_and_default_member_roles_only(settings):
    held = codes(make_user())

    assert {BASELINE_CODE, MEMBER_CODE} <= held
    assert not {PLATFORM_ONLY_CODE, AUDITOR_CODE, PROJECT_ADMIN_ONLY} & held
    assert held == registry.role_permission_codes("baseline") | registry.role_permission_codes(DEFAULT_MEMBER)


def test_the_admin_flag_gives_the_admin_role(settings):
    assert PLATFORM_ONLY_CODE in codes(make_user(is_admin=True))


def test_the_maintainer_flag_gives_the_maintainer_role(settings):
    user = User.model_construct(id="m", username="m", is_maintainer=True, is_admin=False, admin_project_names=[])

    assert registry.role_permission_codes("maintainer") <= codes(user)


def test_the_auditor_flag_gives_the_legacy_auditor_role(settings):
    held = codes(make_user(is_auditor=True))

    assert AUDITOR_CODE in held
    assert PLATFORM_ONLY_CODE not in held


def test_a_project_admin_holds_the_project_admin_permissions_in_that_project_only(settings):
    user = make_user(admin_project_names=["alpha", "gamma"])

    assert PROJECT_ADMIN_ONLY in codes(user, "alpha")
    assert PROJECT_ADMIN_ONLY not in codes(user, "beta")
    assert PROJECT_ADMIN_ONLY not in codes(user, None)
    assert PROJECT_ADMIN_ONLY not in codes(user, "Alpha")


def test_the_scoped_permissions_name_the_admin_projects_whatever_the_requested_project(settings):
    user = make_user(admin_project_names=["alpha", "gamma"])

    scoped = read(user, "beta").scoped

    assert scoped[PROJECT_ADMIN_ONLY] == frozenset({"alpha", "gamma"})
    assert scoped == read(user, None).scoped == read(user, "alpha").scoped
    assert not set(scoped) & codes(user, "beta")


@pytest.fixture
def project_admin_with_a_platform_code(monkeypatch):
    extended = replace(
        SHIPPED_REGISTRY,
        role_permissions=(*SHIPPED_REGISTRY.role_permissions, RolePermissionEntry(PROJECT_ADMIN, PLATFORM_ONLY_CODE)),
    )
    monkeypatch.setattr(registry, "SHIPPED_REGISTRY", extended)


def test_a_project_admin_never_holds_a_platform_class_permission_through_the_project(
    settings, project_admin_with_a_platform_code
):
    held = read(make_user(admin_project_names=["alpha"]), "alpha")

    assert PROJECT_ADMIN_ONLY in held.permissions
    assert PLATFORM_ONLY_CODE not in held.permissions
    assert PLATFORM_ONLY_CODE not in held.scoped


def test_a_user_with_no_admin_project_has_no_scoped_permission(settings):
    assert read(make_user()).scoped == {}


def test_an_external_user_holds_what_an_internal_user_holds(settings):
    internal = make_user(admin_project_names=["alpha"], user_type="regular")
    external = make_user(admin_project_names=["alpha"], user_type=config.EXTERNAL_USER_TYPE)

    assert read(external, "alpha") == read(internal, "alpha")


def test_a_provisioning_client_holds_the_confined_role_of_each_of_its_permissions(settings, monkeypatch):
    register_client(monkeypatch, ProvisioningPermission.READ_PROJECTS, ProvisioningPermission.MANAGE_BUDGETS)

    held = codes(make_user(CLIENT_ID, is_admin=True, admin_project_names=["alpha"]), "alpha")

    assert held == frozenset({"provisioning:read-projects", "provisioning:manage-budgets"})


def test_a_provisioning_client_with_no_permission_holds_nothing(settings, monkeypatch):
    register_client(monkeypatch)

    assert read(make_user(CLIENT_ID)) == HeldPermissions(frozenset(), {})


def test_the_sync_account_holds_the_sync_role_only(settings, monkeypatch):
    monkeypatch.setattr(config, "IDP_SYNC_SERVICE_ACCOUNT_USERNAME", SYNC_USERNAME)

    held = codes(make_user(SYNC_USERNAME, is_admin=True))

    assert held == registry.role_permission_codes(IDP_SYNC)
    assert "user:sync" in held


def test_an_empty_sync_setting_confines_nobody(settings):
    assert MEMBER_CODE in codes(make_user(""))


def test_the_author_mcp_codes_follow_the_custom_mcp_servers_setting(settings):
    user = make_user()
    settings.mcp_disabled = True
    disabled = codes(user)
    settings.mcp_disabled = False
    enabled = codes(user)

    assert enabled - disabled == AUTHOR_MCP
    assert disabled - enabled == frozenset()


def test_the_llm_key_code_follows_the_personal_litellm_setting_for_a_member_only(settings):
    member, admin = make_user(), make_user("boss", is_admin=True)
    settings.personal_litellm = False
    member_off, admin_off = codes(member), codes(admin)
    settings.personal_litellm = True

    assert codes(member) - member_off == frozenset({LLM_KEY})
    assert codes(admin) == admin_off
    assert LLM_KEY in admin_off


@pytest.mark.parametrize(
    ("tuning", "tuned"),
    [
        ({"enabled": True, "roles": ["admin"]}, {"admin", "maintainer"}),
        ({"enabled": True, "roles": ["maintainer"]}, {"maintainer"}),
        ({"enabled": True, "roles": ["auditor"]}, {"auditor"}),
        ({"enabled": True, "roles": ["admin", "unknown"]}, {"admin", "maintainer"}),
        ({"enabled": True, "roles": ["unknown"]}, set()),
        ({"enabled": True, "roles": None}, set()),
        ({"enabled": True}, set()),
        ({"enabled": False, "roles": ["admin", "maintainer", "auditor"]}, set()),
        ({"roles": ["admin", "maintainer", "auditor"]}, set()),
        (None, set()),
    ],
    ids=[
        "admin",
        "maintainer",
        "auditor",
        "unknown-ignored",
        "only-unknown",
        "roles-none",
        "roles-missing",
        "disabled",
        "enabled-missing",
        "tuning-missing",
    ],
)
def test_the_tune_code_goes_to_the_roles_listed_in_the_tuning_setting(settings, tuning, tuned):
    users = {
        "admin": make_user("a", is_admin=True),
        "maintainer": User.model_construct(
            id="m", username="m", is_maintainer=True, is_admin=False, admin_project_names=[]
        ),
        "auditor": make_user("u", is_auditor=True),
        "regular": make_user("r"),
    }
    settings.tuning = tuning

    holders = {name for name, user in users.items() if TUNE in codes(user)}

    assert holders == tuned


TUNING_STATES = [
    {"enabled": False, "roles": ["admin", "maintainer", "auditor"]},
    {"enabled": True, "roles": ["admin"]},
    {"enabled": True, "roles": ["maintainer"]},
    {"enabled": True, "roles": ["auditor"]},
]
USER_KINDS = {
    "regular": {},
    "admin": {"is_admin": True},
    "maintainer": {"is_maintainer": True},
    "auditor": {"is_auditor": True},
}


def _custom_mcp_allowed() -> bool:
    try:
        MCPAccessControlService.check_restricted([MCPServerDetails(name="custom")])
    except ValidationException:
        return False
    return True


def _litellm_allowed(user: User) -> bool:
    try:
        user_settings._validate_litellm_user_setting_access(user)
    except (HTTPException, ExtendedHTTPException):
        return False
    return True


def test_the_translated_codes_agree_with_what_the_product_checks_decide(settings):
    for kind, tuning, personal_litellm, mcp_disabled in itertools.product(
        USER_KINDS, TUNING_STATES, (True, False), (True, False)
    ):
        case = (kind, tuning, personal_litellm, mcp_disabled)
        user = make_user(kind, **USER_KINDS[kind])
        settings.tuning, settings.personal_litellm, settings.mcp_disabled = tuning, personal_litellm, mcp_disabled

        held = codes(user)

        assert (TUNE in held) is user_can_tune(user, usage_handler.load_defaults()), case
        assert (AUTHOR_MCP & held) == (AUTHOR_MCP if _custom_mcp_allowed() else frozenset()), case
        assert (LLM_KEY in held) is _litellm_allowed(user), case


@pytest.fixture
def seeded(sync_engine, settings):
    seed_shipped_registry()
    set_mode(sync_engine, AcsMode.LEGACY)
    return sync_engine


def _capabilities(user: User):
    return facade.capabilities(make_context(user, "corr"), "alpha", SITE)


def test_a_legacy_read_touches_no_acs_table_but_the_mode(seeded):
    user = make_user(admin_project_names=["alpha"])

    with statements() as executed:
        result = _capabilities(user)

    acs_statements = [statement for statement in executed if "acs_" in statement]
    assert acs_statements == mode_reads(executed)
    assert len(acs_statements) == 1
    assert PROJECT_ADMIN_ONLY in result.permissions


def test_assignments_and_the_role_permission_table_do_not_change_a_legacy_read(seeded):
    user = make_user(admin_project_names=["alpha"])
    before = _capabilities(user)
    add_subject(seeded, user.id)
    add_assignment(seeded, user.id, ACCESS_AUDITOR)
    add_assignment(seeded, user.id, ADMIN)
    with seeded.begin() as connection:
        connection.exec_driver_sql("DELETE FROM acs_role_permission")

    assert _capabilities(user) == before


def test_shadow_answers_with_the_legacy_result_and_writes_nothing(seeded):
    user = make_user(admin_project_names=["alpha"])
    legacy = _capabilities(user)
    set_mode(seeded, AcsMode.SHADOW)

    with statements() as executed:
        shadow = _capabilities(user)

    assert (shadow.permissions, shadow.scoped) == (legacy.permissions, legacy.scoped)
    assert shadow.mode is AcsMode.SHADOW
    assert not [s for s in executed if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
