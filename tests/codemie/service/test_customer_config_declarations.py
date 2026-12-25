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

import pytest

from codemie.configs.codeminions_limits import LIMIT_STOP_GRACE_SECONDS_DEFAULT
from codemie.service.customer_config_declarations import (
    CODEMINIONS,
    COHORTS,
    DECLARATIONS,
    HOSTED_APPLICATIONS,
    MCP_CUSTOM_SERVERS_DISABLED,
    SCHEDULERS,
    WORKSPACE_SCRIPT_BRIDGE,
    FieldDeclaration,
    FieldType,
    Markup,
    SettingDeclaration,
    by_component_id,
    by_key,
    build_key,
)
from codemie.service.dynamic_config_service import DynamicConfigService


@pytest.mark.parametrize(
    "component_id, expected_key",
    [
        ("chatDisclaimer", "CUSTOMER_CONFIG__CHAT_DISCLAIMER"),
        ("features:webSearch", "CUSTOMER_CONFIG__FEATURES__WEB_SEARCH"),
        ("mcpAuthTimeoutSeconds", "CUSTOMER_CONFIG__MCP_AUTH_TIMEOUT_SECONDS"),
        ("applications:test-mate", "CUSTOMER_CONFIG__APPLICATIONS__TEST_MATE"),
    ],
)
def test_key_is_derived_from_component_id(component_id, expected_key):
    assert build_key(component_id) == expected_key


@pytest.mark.parametrize(
    "component_id",
    ["chatDisclaimer", "features:webSearch", "applications:test-mate", "banner"],
)
def test_derived_key_satisfies_dynamic_config_key_pattern(component_id):
    assert DynamicConfigService.KEY_PATTERN.match(build_key(component_id))


def test_declaration_exposes_its_derived_key():
    declaration = SettingDeclaration(
        component_id="features:webSearch",
        label="Web search",
        fields=[FieldDeclaration(name="enabled", type=FieldType.SWITCH, label="Enabled")],
    )

    assert declaration.key == "CUSTOMER_CONFIG__FEATURES__WEB_SEARCH"


def test_chat_disclaimer_is_declared():
    declaration = by_component_id("chatDisclaimer")

    assert declaration is not None
    field_names = [field.name for field in declaration.fields]
    assert field_names == ["enabled", "text"]


def test_chat_disclaimer_text_field_carries_markdown_markup():
    declaration = by_component_id("chatDisclaimer")
    text_field = next(field for field in declaration.fields if field.name == "text")

    assert text_field.type is FieldType.TEXTAREA
    assert text_field.markup is Markup.MARKDOWN
    assert text_field.max_length is not None


def test_lookup_by_key_matches_lookup_by_component_id():
    declaration = by_component_id("chatDisclaimer")

    assert by_key(declaration.key) is declaration


def test_undeclared_component_is_not_resolvable():
    assert by_component_id("features:dynamicCodeInterpreter") is None
    assert by_key("CUSTOMER_CONFIG__FEATURES__DYNAMIC_CODE_INTERPRETER") is None


def test_every_declaration_has_a_unique_key():
    keys = [declaration.key for declaration in DECLARATIONS]

    assert len(keys) == len(set(keys))


def test_banner_is_declared_with_its_four_fields():
    declaration = by_component_id("banner")

    assert declaration is not None
    assert declaration.key == "CUSTOMER_CONFIG__BANNER"
    assert [field.name for field in declaration.fields] == [
        "enabled",
        "message",
        "linkLabel",
        "linkRoute",
    ]


def test_banner_link_route_is_a_length_limited_input():
    declaration = by_component_id("banner")
    link_route = next(field for field in declaration.fields if field.name == "linkRoute")

    assert link_route.type is FieldType.INPUT
    assert link_route.max_length == 200


def test_banner_message_is_plain_text_with_a_length_limit():
    declaration = by_component_id("banner")
    message = next(field for field in declaration.fields if field.name == "message")

    assert message.type is FieldType.TEXTAREA
    assert message.markup is Markup.PLAIN
    assert message.max_length == 1000


def test_release_notes_recent_count_is_declared():
    declaration = by_component_id("releaseNotesRecentCount")

    assert declaration is not None
    field_names = [field.name for field in declaration.fields]
    assert field_names == ["recentReleaseCount"]
    assert declaration.key == "CUSTOMER_CONFIG__RELEASE_NOTES_RECENT_COUNT"


def test_release_notes_recent_count_field_is_a_digit_only_input():
    declaration = by_component_id("releaseNotesRecentCount")
    count_field = next(field for field in declaration.fields if field.name == "recentReleaseCount")

    assert count_field.type is FieldType.INPUT
    assert count_field.required is False
    assert count_field.pattern == r"^[1-9][0-9]*$"


def test_schedulers_declaration_registered():
    ids = [d.component_id for d in DECLARATIONS]
    assert "features:schedulersView" in ids


def test_schedulers_declaration_has_enabled_switch():
    assert SCHEDULERS.component_id == "features:schedulersView"
    assert SCHEDULERS.label == "Schedulers"
    field_names = {f.name for f in SCHEDULERS.fields}
    assert "enabled" in field_names
    enabled_field = next(f for f in SCHEDULERS.fields if f.name == "enabled")
    assert enabled_field.type is FieldType.SWITCH


def test_by_component_id_finds_schedulers():
    decl = by_component_id("features:schedulersView")
    assert decl is not None
    assert decl is SCHEDULERS


def test_mcp_custom_servers_disabled_declaration_registered():
    ids = [d.component_id for d in DECLARATIONS]
    assert "mcpCustomServersDisabled" in ids


def test_mcp_custom_servers_disabled_has_enabled_switch():
    assert MCP_CUSTOM_SERVERS_DISABLED.component_id == "mcpCustomServersDisabled"
    assert MCP_CUSTOM_SERVERS_DISABLED.label == "MCP Custom Servers Disabled"
    field_names = {f.name for f in MCP_CUSTOM_SERVERS_DISABLED.fields}
    assert field_names == {"enabled"}
    enabled_field = next(f for f in MCP_CUSTOM_SERVERS_DISABLED.fields if f.name == "enabled")
    assert enabled_field.type is FieldType.SWITCH


def test_by_component_id_finds_mcp_custom_servers_disabled():
    decl = by_component_id("mcpCustomServersDisabled")
    assert decl is not None
    assert decl is MCP_CUSTOM_SERVERS_DISABLED


def test_workspace_script_bridge_is_editable_at_runtime():
    assert by_component_id("features:workspaceScriptBridge") is WORKSPACE_SCRIPT_BRIDGE
    assert WORKSPACE_SCRIPT_BRIDGE.key == "CUSTOMER_CONFIG__FEATURES__WORKSPACE_SCRIPT_BRIDGE"
    assert DynamicConfigService.KEY_PATTERN.match(WORKSPACE_SCRIPT_BRIDGE.key)


def test_workspace_script_bridge_exposes_the_switch_and_the_limits():
    fields = {field.name: field for field in WORKSPACE_SCRIPT_BRIDGE.fields}
    assert set(fields) == {"enabled", "timeoutSeconds", "maxParallelCalls"}
    assert fields["enabled"].type is FieldType.SWITCH
    for name in ("timeoutSeconds", "maxParallelCalls"):
        assert fields[name].type is FieldType.INPUT
        assert fields[name].pattern == r"^[1-9][0-9]*$"
        assert fields[name].max_length == 3


def test_the_parallel_calls_field_says_it_is_a_ceiling_and_what_lowers_it():
    description = {field.name: field for field in WORKSPACE_SCRIPT_BRIDGE.fields}["maxParallelCalls"].description

    assert "ceiling" in description
    assert "process-wide limit" in description


def test_workspace_script_bridge_description_does_not_claim_pooled_only() -> None:
    description = WORKSPACE_SCRIPT_BRIDGE.description
    assert "pooled" not in description.lower()
    assert "Applies to runs that start after the change" in description


def test_marketplace_threshold_defaults_match_the_python_defaults():
    """Guards against the two default sources (this declaration and
    configs/marketplace_management.py's _THRESHOLD_DEFAULTS) drifting apart."""
    from codemie.configs.marketplace_management import _THRESHOLD_DEFAULTS

    declaration = by_component_id("marketplaceThresholds")
    declared = {field.name: field.default for field in declaration.fields}

    assert declared == {json_key: str(default) for json_key, (_, default) in _THRESHOLD_DEFAULTS.items()}


@pytest.mark.parametrize(
    "component_id",
    [
        "marketplaceCoreGates",
        "marketplacePolishGates",
        "marketplaceSimilarity",
    ],
)
def test_new_marketplace_declarations_registered(component_id):
    from codemie.service.customer_config_declarations import _BY_COMPONENT_ID, _BY_KEY

    assert component_id in _BY_COMPONENT_ID
    assert any(d.component_id == component_id for d in DECLARATIONS)
    assert _BY_COMPONENT_ID[component_id].key in _BY_KEY


def test_hosted_applications_is_declared_with_an_enabled_switch():
    assert by_component_id("features:hostedApplications") is HOSTED_APPLICATIONS
    assert HOSTED_APPLICATIONS.key == "CUSTOMER_CONFIG__FEATURES__HOSTED_APPLICATIONS"
    [field] = HOSTED_APPLICATIONS.fields
    assert (field.name, field.type) == ("enabled", FieldType.SWITCH)


def test_cohorts_is_one_switch_for_the_pages_and_the_model_limit():
    assert by_component_id("features:cohortsEnabled") is COHORTS
    assert by_component_id("features:cohortModelAccess") is None
    assert COHORTS.key == "CUSTOMER_CONFIG__FEATURES__COHORTS_ENABLED"
    [field] = COHORTS.fields
    assert (field.name, field.type) == ("enabled", FieldType.SWITCH)
    assert COHORTS.empty_value() == {"enabled": False}


def test_codeminions_is_one_block_with_the_switch_and_the_public_host_groups():
    assert by_component_id("features:codeminions") is CODEMINIONS
    assert CODEMINIONS.key == "CUSTOMER_CONFIG__FEATURES__CODEMINIONS"
    switch, groups, *_ = CODEMINIONS.fields
    assert (switch.name, switch.type) == ("enabled", FieldType.SWITCH)
    assert (groups.name, groups.type) == ("groups", FieldType.TEXTAREA)
    assert groups.default == ""
    assert groups.max_length == 10000
    assert CODEMINIONS.empty_value() == {
        "enabled": False,
        "groups": "",
        "projectConcurrencyLimit": "10",
        "memberConcurrencyLimit": "3",
        "userLiveMax": "",
        "projectComputeLimitHours": "1000",
        "memberComputeLimitHours": "200",
        "computeWarningPercent": "80",
        "limitStopGraceSeconds": str(LIMIT_STOP_GRACE_SECONDS_DEFAULT),
    }


def test_codeminions_declares_the_limit_stop_grace_field():
    field = next(f for f in CODEMINIONS.fields if f.name == "limitStopGraceSeconds")

    assert field.type == FieldType.INPUT
    assert field.default == str(LIMIT_STOP_GRACE_SECONDS_DEFAULT)
    assert field.validator is not None
    assert field.label == "Limit-stop grace period (seconds)"
    assert field.description == (
        "Seconds an in-flight agent turn may finish after monthly compute quota is reached "
        "before soft interrupt and checkpoint."
    )
    assert field.pattern == r"^[1-9][0-9]*$"


def test_the_public_host_groups_have_no_declaration_of_their_own():
    assert by_component_id("features:codeminionsPublicHostGroups") is None


def test_public_host_groups_ids_equal_the_reader_constants():
    from codemie.configs.public_hosts import CODEMINIONS_COMPONENT_ID, PUBLIC_HOST_GROUPS_FIELD

    assert CODEMINIONS.component_id == CODEMINIONS_COMPONENT_ID
    assert PUBLIC_HOST_GROUPS_FIELD in CODEMINIONS.field_names


def test_public_host_groups_field_states_the_format_and_the_empty_rule():
    groups = next(field for field in CODEMINIONS.fields if field.name == "groups")
    text = f"{groups.label} {groups.description}"

    assert "Public host groups" in text
    assert "id | label | host1, host2" in text
    assert "Empty means use the file" in text


def test_codeminions_declaration_exposes_admin_link_and_disable_behavior_note():
    from codemie.service.customer_config_declarations import SettingLink

    assert CODEMINIONS.link == SettingLink(
        label="Manage sessions and snapshots",
        path="/settings/administration/codeminions",
    )
    assert CODEMINIONS.description is not None
    assert "existing sessions" in CODEMINIONS.description.lower()
    for decl in DECLARATIONS:
        if decl is not CODEMINIONS:
            assert decl.link is None
