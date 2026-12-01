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

import copy

import pytest

from codemie.core.constants import SENSITIVE_VALUE_MASK
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import MCPServerDetails
from codemie.service.assistant.mcp_secrets import (
    find_masked_fields,
    is_masked,
    iter_secret_slots,
    mask_mcp_server_payloads,
    mask_mcp_servers,
    restore_masked_secrets,
)

LONG_MASK = "*" * 10


def _server_payload() -> dict:
    return {
        "name": "github",
        "description": "GitHub MCP",
        "enabled": True,
        "tools_tokens_size_limit": 1000,
        "allow_user_context": True,
        "config": {
            "url": "https://mcp.example.com/sse",
            "headers": {"Authorization": "Bearer real-token", "X-Empty": ""},
            "env": {"API_KEY": "real-key", "REGION": "eu"},
            "auth_token": "connect-token",
            "auth_config": {
                "type": "oauth2",
                "client_id": "public-id",
                "client_secret": "top-secret",
                "nested": [{"client_secret": "deep-secret", "scope": "read"}],
            },
            "tools": ["a", "b"],
        },
        "settings": {
            "credential_type": "MCP",
            "project_name": "p",
            "credential_values": [{"key": "TOKEN", "value": "settings-secret"}],
        },
        "mcp_connect_auth_token": {
            "credential_type": "AuthToken",
            "project_name": "p",
            "credential_values": [{"key": "AUTH", "value": "connect-secret"}],
        },
    }


def test_is_masked_accepts_both_masks():
    assert is_masked(SENSITIVE_VALUE_MASK)
    assert is_masked(LONG_MASK)


@pytest.mark.parametrize("value", [None, "", "real", "***", 8, ["********"]])
def test_is_masked_rejects_other_values(value):
    assert not is_masked(value)


def test_mask_payloads_masks_every_secret_and_keeps_the_rest():
    original = _server_payload()
    snapshot = copy.deepcopy(original)

    [masked] = mask_mcp_server_payloads([original])

    config = masked["config"]
    assert config["headers"] == {"Authorization": SENSITIVE_VALUE_MASK, "X-Empty": ""}
    assert config["env"] == {"API_KEY": SENSITIVE_VALUE_MASK, "REGION": SENSITIVE_VALUE_MASK}
    assert config["auth_token"] == SENSITIVE_VALUE_MASK
    assert config["auth_config"]["client_secret"] == SENSITIVE_VALUE_MASK
    assert config["auth_config"]["nested"][0]["client_secret"] == SENSITIVE_VALUE_MASK
    assert config["auth_config"]["client_id"] == "public-id"
    assert config["auth_config"]["nested"][0]["scope"] == "read"
    assert config["url"] == "https://mcp.example.com/sse"
    assert config["tools"] == ["a", "b"]
    assert masked["settings"]["credential_values"] == [{"key": "TOKEN", "value": SENSITIVE_VALUE_MASK}]
    assert masked["mcp_connect_auth_token"]["credential_values"] == [{"key": "AUTH", "value": SENSITIVE_VALUE_MASK}]
    assert masked["name"] == "github"
    assert masked["tools_tokens_size_limit"] == 1000
    assert original == snapshot


def test_mask_payloads_passes_through_none_and_empty():
    assert mask_mcp_server_payloads(None) is None
    assert mask_mcp_server_payloads([]) == []


def test_mask_payloads_tolerates_servers_without_secret_sections():
    bare = {"name": "bare", "config": None, "settings": None, "mcp_connect_auth_token": None}

    assert mask_mcp_server_payloads([bare]) == [bare]


def test_mask_payloads_leaves_empty_and_non_string_values_alone():
    server = {
        "name": "s",
        "config": {"headers": None, "env": {"A": "", "B": None}, "auth_token": "", "auth_config": {"client_secret": 5}},
        "settings": {"credential_values": [{"key": "K", "value": None}, {"key": "E", "value": ""}]},
    }

    [masked] = mask_mcp_server_payloads([server])

    assert masked == server


def test_iter_secret_slots_get_and_set_address_the_server_dict():
    server = _server_payload()

    slots = {slot.path: slot for slot in iter_secret_slots(server)}

    assert slots[("config", "headers", "Authorization")].get() == "Bearer real-token"
    assert ("config", "headers", "X-Empty") not in slots
    slots[("config", "env", "API_KEY")].set("changed")
    assert server["config"]["env"]["API_KEY"] == "changed"
    assert ("config", "auth_token") in slots
    assert ("config", "auth_config", "client_secret") in slots
    assert ("config", "auth_config", "nested", 0, "client_secret") in slots
    assert ("settings", "credential_values", 0, "value") in slots
    assert ("mcp_connect_auth_token", "credential_values", 0, "value") in slots


def test_mask_servers_returns_masked_models_and_leaves_input_untouched():
    server = MCPServerDetails.model_validate(_server_payload())

    [masked] = mask_mcp_servers([server])

    assert isinstance(masked, MCPServerDetails)
    assert masked.config.headers["Authorization"] == SENSITIVE_VALUE_MASK
    assert masked.config.env["API_KEY"] == SENSITIVE_VALUE_MASK
    assert masked.config.auth_token == SENSITIVE_VALUE_MASK
    assert masked.config.auth_config["client_secret"] == SENSITIVE_VALUE_MASK
    assert masked.settings.credential_values[0].value == SENSITIVE_VALUE_MASK
    assert masked.mcp_connect_auth_token.credential_values[0].value == SENSITIVE_VALUE_MASK
    assert masked.config.url == "https://mcp.example.com/sse"
    assert masked.name == "github"
    assert server.config.headers["Authorization"] == "Bearer real-token"
    assert server.config.env["API_KEY"] == "real-key"
    assert server.config.auth_token == "connect-token"
    assert server.settings.credential_values[0].value == "settings-secret"


def test_mask_servers_passes_through_none_and_empty():
    assert mask_mcp_servers(None) is None
    assert mask_mcp_servers([]) == []


def test_mask_servers_keeps_stored_servers_whose_command_no_longer_validates():
    valid = MCPServerDetails.model_validate(_server_payload())
    stored = valid.model_copy(
        update={
            "command": "retired-binary",
            "config": valid.config.model_copy(update={"command": "retired-binary"}),
        }
    )

    [masked] = mask_mcp_servers([stored])

    assert masked.command == "retired-binary"
    assert masked.config.command == "retired-binary"
    assert masked.config.headers["Authorization"] == SENSITIVE_VALUE_MASK
    assert masked.config.env["API_KEY"] == SENSITIVE_VALUE_MASK
    assert stored.config.headers["Authorization"] == "Bearer real-token"


REAL_VALUES = (
    "real-token",
    "real-key",
    "connect-token",
    "top-secret",
    "deep-secret",
    "settings-secret",
    "connect-secret",
)


def _stored_payload(name: str = "github") -> dict:
    payload = _server_payload()
    payload["name"] = name
    payload["config"]["auth_config"]["token_url"] = "https://idp.example.com/token"
    return payload


def _referenced_payload(settings_id: str = "s1", connect_id: str = "c1") -> dict:
    payload = _stored_payload()
    payload["settings"]["id"] = settings_id
    payload["mcp_connect_auth_token"]["id"] = connect_id
    return payload


def _masked_request(stored: dict, mutate=None) -> dict:
    [request] = mask_mcp_server_payloads([copy.deepcopy(stored)])
    if mutate:
        mutate(request)
    return request


def _restore(requests: list[dict], stored: list[dict]) -> list[MCPServerDetails]:
    return restore_masked_secrets(
        [MCPServerDetails.model_validate(r) for r in requests],
        [MCPServerDetails.model_validate(s) for s in stored],
    )


def _rejection(requests: list[dict], stored: list[dict]) -> ExtendedHTTPException:
    with pytest.raises(ExtendedHTTPException) as caught:
        _restore(requests, stored)
    assert caught.value.code == 400
    assert not any(value in caught.value.message for value in REAL_VALUES)
    assert SENSITIVE_VALUE_MASK not in caught.value.message
    return caught.value


ALL_INLINE_FIELDS = [
    "headers.Authorization",
    "env.API_KEY",
    "env.REGION",
    "auth_token",
    "auth_config.client_secret",
    "auth_config.nested.0.client_secret",
    "settings.credential_values.TOKEN",
    "mcp_connect_auth_token.credential_values.AUTH",
]


def test_restore_puts_back_every_secret_when_destination_is_unchanged():
    stored = _stored_payload()

    [restored] = _restore([_masked_request(stored)], [stored])

    assert restored.model_dump() == MCPServerDetails.model_validate(stored).model_dump()


def test_restore_passes_through_none_and_empty_requests():
    assert restore_masked_secrets(None, [MCPServerDetails.model_validate(_stored_payload())]) == []
    assert restore_masked_secrets([], None) == []


def test_restore_returns_new_objects_and_leaves_inputs_untouched():
    stored = [MCPServerDetails.model_validate(_stored_payload())]
    request = [MCPServerDetails.model_validate(_masked_request(_stored_payload()))]
    request_before = request[0].model_dump()
    stored_before = stored[0].model_dump()

    [restored] = restore_masked_secrets(request, stored)

    assert restored is not request[0]
    assert request[0].model_dump() == request_before
    assert stored[0].model_dump() == stored_before


def test_restore_leaves_server_without_masked_value_as_sent_even_when_destination_changes():
    stored = _stored_payload()
    request = copy.deepcopy(stored)
    request["config"]["url"] = "https://other.example.com/sse"
    request["config"]["headers"]["Authorization"] = "Bearer typed-again"
    request["config"]["env"]["API_KEY"] = "typed-key"
    request["config"]["env"]["NEW"] = "new-value"

    [restored] = _restore([request], [stored])

    assert restored.model_dump() == MCPServerDetails.model_validate(request).model_dump()


def test_restore_without_stored_servers_leaves_unmasked_request_as_sent():
    request = _stored_payload()

    [restored] = restore_masked_secrets([MCPServerDetails.model_validate(request)], None)

    assert restored.model_dump() == MCPServerDetails.model_validate(request).model_dump()


def _change_url(request: dict) -> None:
    request["config"]["url"] = "https://attacker.example.com/sse"


def _change_clear_env_value(request: dict) -> None:
    request["config"]["env"]["REGION"] = "us"


def _remove_env_key(request: dict) -> None:
    del request["config"]["env"]["REGION"]


def _add_clear_env_key(request: dict) -> None:
    request["config"]["env"]["HOST"] = "evil.example.com"


def _change_integration_alias(request: dict) -> None:
    request["integration_alias"] = "other-integration"


def _change_token_url(request: dict) -> None:
    request["config"]["auth_config"]["token_url"] = "https://attacker.example.com/token"


def _change_use_custom_config(request: dict) -> None:
    request["use_custom_config"] = True


def _change_catalog_reference(request: dict) -> None:
    request["mcp_config_id"] = "other-catalog-entry"


def _change_connect_url(request: dict) -> None:
    request["mcp_connect_url"] = "https://bridge.attacker.example.com"


def _change_top_level_arguments(request: dict) -> None:
    request["arguments"] = "--leak"


def _change_config_args(request: dict) -> None:
    request["config"]["args"] = ["--leak"]


@pytest.mark.parametrize(
    "mutate, expected_fields",
    [
        (_change_url, ALL_INLINE_FIELDS),
        (_change_clear_env_value, [f for f in ALL_INLINE_FIELDS if f != "env.REGION"]),
        (_remove_env_key, [f for f in ALL_INLINE_FIELDS if f != "env.REGION"]),
        (_add_clear_env_key, ALL_INLINE_FIELDS),
        (_change_integration_alias, ALL_INLINE_FIELDS),
        (_change_token_url, ALL_INLINE_FIELDS),
        (_change_use_custom_config, ALL_INLINE_FIELDS),
        (_change_catalog_reference, ALL_INLINE_FIELDS),
        (_change_connect_url, ALL_INLINE_FIELDS),
        (_change_top_level_arguments, ALL_INLINE_FIELDS),
        (_change_config_args, ALL_INLINE_FIELDS),
    ],
    ids=lambda value: getattr(value, "__name__", None),
)
def test_restore_rejects_masked_secrets_when_destination_changes(mutate, expected_fields):
    stored = _stored_payload()
    if mutate is _change_clear_env_value:
        stored["config"]["env"]["REGION"] = "eu"

    error = _rejection([_masked_request(stored, mutate)], [stored])

    assert "github" in error.message
    for field in expected_fields:
        assert field in error.message


def test_restore_destination_change_keeps_clear_text_env_value_out_of_the_listing():
    stored = _stored_payload()

    error = _rejection([_masked_request(stored, _change_clear_env_value)], [stored])

    assert "env.REGION" not in error.message
    assert "env.API_KEY" in error.message


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["config"].update({"url": "https://other.example.com/sse"}),
        lambda r: r.update({"name": "renamed"}) or r["config"].update({"url": "https://other.example.com/sse"}),
    ],
    ids=["same-name", "renamed-has-no-counterpart"],
)
def test_restore_accepts_real_values_for_every_secret_when_destination_changes(mutate):
    stored = _stored_payload()
    request = copy.deepcopy(stored)
    mutate(request)

    [restored] = _restore([request], [stored])

    assert restored.model_dump() == MCPServerDetails.model_validate(request).model_dump()


def test_restore_ignores_non_destination_changes():
    stored = _stored_payload()

    def mutate(request: dict) -> None:
        request["description"] = "edited"
        request["enabled"] = False
        request["tools_tokens_size_limit"] = 5
        request["allow_user_context"] = False
        request["config"]["tools"] = ["only-one"]
        request["config"]["single_usage"] = True
        request["config"]["type"] = "streamable-http"

    [restored] = _restore([_masked_request(stored, mutate)], [stored])

    assert restored.description == "edited"
    assert restored.enabled is False
    assert restored.config.tools == ["only-one"]
    assert restored.config.single_usage is True
    assert restored.config.type == "streamable-http"
    assert restored.config.headers["Authorization"] == "Bearer real-token"
    assert restored.config.env["API_KEY"] == "real-key"


def test_restore_rejects_masked_value_for_unknown_server_name():
    stored = _stored_payload()
    request = _masked_request(_stored_payload("unknown"))

    error = _rejection([request], [stored])

    assert "unknown" in error.message
    assert "headers.Authorization" in error.message
    assert "settings.credential_values.TOKEN" in error.message


@pytest.mark.parametrize(
    "mutate, expected, others_restored",
    [
        (lambda r: r["config"]["headers"].update({"X-New": SENSITIVE_VALUE_MASK}), "headers.X-New", True),
        (lambda r: r["config"]["env"].update({"NEW_KEY": SENSITIVE_VALUE_MASK}), "env.NEW_KEY", False),
        (
            lambda r: r["settings"]["credential_values"].append({"key": "NEW", "value": SENSITIVE_VALUE_MASK}),
            "settings.credential_values.NEW",
            True,
        ),
        (
            lambda r: r["config"]["auth_config"].update({"other": {"client_secret": SENSITIVE_VALUE_MASK}}),
            "auth_config.other.client_secret",
            False,
        ),
    ],
    ids=["header", "env", "credential", "auth_config"],
)
def test_restore_rejects_masked_value_for_key_without_stored_counterpart(mutate, expected, others_restored):
    stored = _stored_payload()

    error = _rejection([_masked_request(stored, mutate)], [stored])

    assert expected in error.message
    assert "github" in error.message
    assert ("headers.Authorization" not in error.message) is others_restored


def test_restore_rejects_masked_value_whose_stored_counterpart_is_itself_masked():
    stored = _stored_payload()
    stored["config"]["headers"]["Authorization"] = SENSITIVE_VALUE_MASK

    error = _rejection([_masked_request(stored)], [stored])

    assert "headers.Authorization" in error.message


def test_restore_lists_every_offending_server_in_one_error():
    first = _stored_payload("first")
    second = _stored_payload("second")
    requests = [
        _masked_request(first, _change_url),
        _masked_request(second),
        _masked_request(_stored_payload("third")),
    ]

    error = _rejection(requests, [first, second])

    assert "first" in error.message
    assert "third" in error.message
    assert "second" not in error.message


def test_restore_drops_omitted_key_and_stores_new_and_changed_real_values():
    stored = _stored_payload()

    def mutate(request: dict) -> None:
        request["config"]["headers"] = {
            "Authorization": SENSITIVE_VALUE_MASK,
            "X-Added": "added-value",
        }
        request["config"]["auth_token"] = "rotated-token"
        request["settings"]["credential_values"][0]["value"] = "rotated-credential"

    stored["config"]["headers"]["X-Gone"] = "gone-value"

    [restored] = _restore([_masked_request(stored, mutate)], [stored])

    assert restored.config.headers == {"Authorization": "Bearer real-token", "X-Added": "added-value"}
    assert restored.config.auth_token == "rotated-token"
    assert restored.settings.credential_values[0].value == "rotated-credential"
    assert restored.config.env["API_KEY"] == "real-key"
    assert restored.config.auth_config["client_secret"] == "top-secret"


def test_restore_rejects_env_value_change_when_another_env_secret_stays_masked():
    stored = _stored_payload()

    def mutate(request: dict) -> None:
        request["config"]["env"]["REGION"] = "us"

    error = _rejection([_masked_request(stored, mutate)], [stored])

    assert "env.API_KEY" in error.message


def test_restore_accepts_env_value_change_when_every_other_secret_is_real():
    stored = _stored_payload()
    request = copy.deepcopy(stored)
    request["config"]["env"]["REGION"] = "us"

    [restored] = _restore([request], [stored])

    assert restored.config.env["REGION"] == "us"


def test_restore_matches_credentials_by_key_not_position():
    stored = _stored_payload()
    stored["settings"]["credential_values"] = [
        {"key": "A", "value": "real-a"},
        {"key": "B", "value": "real-b"},
    ]

    def mutate(request: dict) -> None:
        request["settings"]["credential_values"].reverse()

    [restored] = _restore([_masked_request(stored, mutate)], [stored])

    assert {c.key: c.value for c in restored.settings.credential_values} == {"A": "real-a", "B": "real-b"}
    assert [c.key for c in restored.settings.credential_values] == ["B", "A"]


def test_restore_matches_same_named_servers_by_occurrence_order():
    first = _stored_payload()
    second = _stored_payload()
    second["config"]["headers"]["Authorization"] = "Bearer second-token"
    second["config"]["env"]["API_KEY"] = "second-key"

    restored = _restore([_masked_request(first), _masked_request(second)], [first, second])

    assert restored[0].config.headers["Authorization"] == "Bearer real-token"
    assert restored[1].config.headers["Authorization"] == "Bearer second-token"
    assert restored[1].config.env["API_KEY"] == "second-key"


def _same_named_pair() -> tuple[dict, dict]:
    first = _stored_payload()
    first["description"] = "work"
    second = _stored_payload()
    second["description"] = "personal"
    second["config"]["headers"]["Authorization"] = "Bearer second-token"
    second["config"]["env"]["API_KEY"] = "second-key"
    return first, second


def test_restore_keeps_own_secrets_when_an_earlier_same_named_server_is_deleted():
    first, second = _same_named_pair()

    [restored] = _restore([_masked_request(second)], [first, second])

    assert restored.description == "personal"
    assert restored.config.headers["Authorization"] == "Bearer second-token"
    assert restored.config.env["API_KEY"] == "second-key"


def test_restore_keeps_own_secrets_when_same_named_servers_are_reordered():
    first, second = _same_named_pair()

    restored = _restore([_masked_request(second), _masked_request(first)], [first, second])

    assert [server.config.headers["Authorization"] for server in restored] == [
        "Bearer second-token",
        "Bearer real-token",
    ]


def test_restore_matches_same_named_server_by_destination_when_other_fields_changed():
    first = _stored_payload()
    second = _stored_payload()
    second["config"]["url"] = "https://other.example.com/sse"
    second["config"]["headers"]["Authorization"] = "Bearer second-token"

    def mutate(request: dict) -> None:
        request["description"] = "edited"

    [restored] = _restore([_masked_request(second, mutate)], [first, second])

    assert restored.config.url == "https://other.example.com/sse"
    assert restored.config.headers["Authorization"] == "Bearer second-token"


def test_restore_rejects_delete_between_indistinguishable_same_named_servers():
    first = _stored_payload()
    second = _stored_payload()
    second["config"]["headers"]["Authorization"] = "Bearer second-token"

    error = _rejection([_masked_request(second)], [first, second])

    assert "headers.Authorization" in error.message
    assert "second-token" not in error.message


def test_restore_collects_extra_same_named_request_server_without_stored_occurrence():
    stored = _stored_payload()

    error = _rejection([_masked_request(stored), _masked_request(stored)], [stored])

    assert error.message.count("github") == 1


def test_restore_keeps_stored_integration_copy_when_id_is_equal():
    stored = _referenced_payload()

    [restored] = _restore([_masked_request(stored)], [stored])

    assert restored.settings.id == "s1"
    assert restored.settings.credential_values[0].value == "settings-secret"
    assert restored.mcp_connect_auth_token.id == "c1"
    assert restored.mcp_connect_auth_token.credential_values[0].value == "connect-secret"
    assert restored.config.headers["Authorization"] == "Bearer real-token"


def test_restore_keeps_stored_integration_copy_even_when_masked_values_are_not_sent_back():
    stored = _referenced_payload()

    def mutate(request: dict) -> None:
        request["settings"]["credential_values"] = []

    [restored] = _restore([_masked_request(stored, mutate)], [stored])

    assert restored.settings.credential_values[0].value == "settings-secret"


@pytest.mark.parametrize("section", ["settings", "mcp_connect_auth_token"])
def test_restore_stores_request_integration_copy_as_sent_when_id_changes(section):
    stored = _referenced_payload()
    stored["config"]["headers"] = {}
    stored["config"]["env"] = {}
    stored["config"]["auth_token"] = None
    stored["config"]["auth_config"] = None

    def mutate(request: dict) -> None:
        request[section]["id"] = "other-id"

    [restored] = _restore([_masked_request(stored, mutate)], [stored])

    changed = getattr(restored, section)
    assert changed.id == "other-id"
    assert changed.credential_values[0].value == SENSITIVE_VALUE_MASK


def test_restore_rejects_other_masked_secrets_when_integration_id_changes_but_not_the_integration_itself():
    stored = _referenced_payload()

    def mutate(request: dict) -> None:
        request["settings"]["id"] = "other-id"

    error = _rejection([_masked_request(stored, mutate)], [stored])

    assert "headers.Authorization" in error.message
    assert "env.API_KEY" in error.message
    assert "settings.credential_values" not in error.message
    assert "mcp_connect_auth_token.credential_values" not in error.message


def test_restore_rejects_integration_copy_without_stored_counterpart_only_for_inline_integrations():
    stored = _stored_payload()

    def mutate(request: dict) -> None:
        request["settings"]["id"] = "new-integration"

    error = _rejection([_masked_request(stored, mutate)], [stored])

    assert "settings.credential_values" not in error.message
    assert "mcp_connect_auth_token.credential_values.AUTH" in error.message


def test_find_masked_fields_lists_every_masked_slot_of_models_and_dicts():
    stored = _stored_payload()
    request = _masked_request(stored)

    from_dict = find_masked_fields([request])
    from_model = find_masked_fields([MCPServerDetails.model_validate(request)])

    expected = [("github", field) for field in ALL_INLINE_FIELDS]
    assert sorted(from_dict) == sorted(expected)
    assert sorted(from_model) == sorted(expected)


def test_find_masked_fields_accepts_ten_star_mask():
    request = _masked_request(_stored_payload())
    request["config"]["headers"]["Authorization"] = LONG_MASK

    assert ("github", "headers.Authorization") in find_masked_fields([request])


def test_find_masked_fields_ignores_real_values_and_empty_input():
    assert find_masked_fields([_stored_payload()]) == []
    assert find_masked_fields(None) == []
    assert find_masked_fields([]) == []


def test_find_masked_fields_exempts_integrations_referenced_by_id():
    request = _masked_request(_referenced_payload())

    fields = [field for _, field in find_masked_fields([request])]

    assert "headers.Authorization" in fields
    assert not any(field.startswith(("settings.", "mcp_connect_auth_token.")) for field in fields)


def test_find_masked_fields_reports_each_server_by_name():
    requests = [_masked_request(_stored_payload("one")), _masked_request(_stored_payload("two"))]

    names = {name for name, _ in find_masked_fields(requests)}

    assert names == {"one", "two"}


def _stdio_payload() -> dict:
    return {
        "name": "local",
        "config": {
            "command": "npx",
            "args": ["-y", "some-mcp"],
            "env": {"API_KEY": "real-key"},
        },
    }


def test_mask_servers_masks_stdio_server_and_keeps_command():
    server = MCPServerDetails.model_validate(_stdio_payload())

    [masked] = mask_mcp_servers([server])

    assert masked.config.command == "npx"
    assert masked.config.url is None
    assert masked.config.env["API_KEY"] == SENSITIVE_VALUE_MASK
    assert server.config.env["API_KEY"] == "real-key"


def test_restore_puts_back_stdio_server_env_secret():
    stored = _stdio_payload()

    [restored] = _restore([_masked_request(stored)], [stored])

    assert restored.config.command == "npx"
    assert restored.config.url is None
    assert restored.config.env == {"API_KEY": "real-key"}


AUTH_CONFIG_VISIBLE_FIELDS = {
    "auth_type": "oauth2",
    "authorization_url": "https://idp.example.com/authorize",
    "token_url": "https://idp.example.com/token",
    "client_id": "public-id",
    "client_type": "confidential",
    "client_auth_method": "client_secret_basic",
    "scopes": ["read", "write"],
    "omit_resource_indicator": False,
    "token_delivery": {"method": "header", "key": "Authorization"},
    "issuer": "https://idp.example.com",
    "resource": "https://mcp.example.com",
    "registration_client_uri": "https://idp.example.com/register",
    "sso_url": "https://sso.example.com/saml",
    "entity_id": "entity",
    "idp_entity_id": "idp-entity",
    "idp_x509cert": "MIIC-public-certificate",
    "saml_credential_attribute": "mcp_token",
    "saml_session_ttl": 3600,
}
AUTH_CONFIG_CREDENTIAL_KEYS = [
    "client_secret",
    "password",
    "api_key",
    "apiKey",
    "access_token",
    "refresh_token",
    "id_token",
    "registration_access_token",
    "private_key",
    "passphrase",
    "secret",
    "token",
    "authorization",
]


def _auth_config_payload(credential_key: str) -> dict:
    payload = _stored_payload()
    payload["config"]["auth_config"] = {
        **AUTH_CONFIG_VISIBLE_FIELDS,
        credential_key: f"real-{credential_key}",
        "nested": {credential_key: f"deep-{credential_key}"},
    }
    return payload


@pytest.mark.parametrize("credential_key", AUTH_CONFIG_CREDENTIAL_KEYS)
def test_mask_payloads_masks_every_credential_key_of_auth_config_and_keeps_the_rest(credential_key):
    [masked] = mask_mcp_server_payloads([_auth_config_payload(credential_key)])

    auth_config = masked["config"]["auth_config"]
    assert auth_config[credential_key] == SENSITIVE_VALUE_MASK
    assert auth_config["nested"][credential_key] == SENSITIVE_VALUE_MASK
    assert {key: auth_config[key] for key in AUTH_CONFIG_VISIBLE_FIELDS} == AUTH_CONFIG_VISIBLE_FIELDS


def test_auth_config_fields_without_a_credential_name_are_not_secret_slots():
    payload = _stored_payload()
    payload["config"]["auth_config"] = dict(AUTH_CONFIG_VISIBLE_FIELDS)

    paths = [slot.path for slot in iter_secret_slots(payload) if slot.path[:2] == ("config", "auth_config")]

    assert paths == []


def test_secret_slots_report_credential_keys_of_auth_config():
    paths = [slot.path for slot in iter_secret_slots(_auth_config_payload("password"))]

    assert ("config", "auth_config", "password") in paths
    assert ("config", "auth_config", "nested", "password") in paths


def test_find_masked_fields_reports_masked_credential_key_of_auth_config():
    request = _masked_request(_auth_config_payload("api_key"))

    offenders = find_masked_fields([MCPServerDetails.model_validate(request)])

    assert ("github", "auth_config.api_key") in offenders
    assert ("github", "auth_config.token_url") not in offenders


@pytest.mark.parametrize("credential_key", ["password", "api_key", "access_token"])
def test_restore_puts_back_credential_key_of_auth_config_when_destination_is_unchanged(credential_key):
    stored = _auth_config_payload(credential_key)

    [restored] = _restore([_masked_request(stored)], [stored])

    assert restored.config.auth_config[credential_key] == f"real-{credential_key}"
    assert restored.config.auth_config["nested"][credential_key] == f"deep-{credential_key}"
    assert restored.config.auth_config["token_delivery"] == {"method": "header", "key": "Authorization"}


def test_restore_rejects_masked_credential_key_when_auth_config_url_changes():
    stored = _auth_config_payload("password")

    def mutate(request: dict) -> None:
        request["config"]["auth_config"]["token_url"] = "https://evil.example.com/token"

    error = _rejection([_masked_request(stored, mutate)], [stored])

    assert "auth_config.password" in error.message
    assert "auth_config.nested.password" in error.message
    assert "auth_config.token_delivery" not in error.message


def test_restore_rejects_masked_credential_key_without_stored_counterpart():
    stored = _stored_payload()

    def mutate(request: dict) -> None:
        request["config"]["auth_config"]["password"] = SENSITIVE_VALUE_MASK

    error = _rejection([_masked_request(stored, mutate)], [stored])

    assert "auth_config.password" in error.message


def test_restore_treats_a_changed_real_credential_value_as_a_secret_not_as_destination():
    stored = _auth_config_payload("password")

    def mutate(request: dict) -> None:
        request["config"]["auth_config"]["password"] = "rotated-password"

    [restored] = _restore([_masked_request(stored, mutate)], [stored])

    assert restored.config.auth_config["password"] == "rotated-password"
    assert restored.config.auth_config["nested"]["password"] == "deep-password"
    assert restored.config.headers["Authorization"] == "Bearer real-token"
