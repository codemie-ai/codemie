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

"""The kind registry: registration rules, lookup by type and by reserved field, and the loud missing kind.

No reserved config field and no external assistant type exist on this build, so the tests that need them patch a
test-only field (``RESERVED``) and type (``EXTERNAL_TYPE``) into the registry module."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.assistant import ASSISTANT_OWNED_TYPES, RESERVED_CONFIG_FIELDS, AssistantType
from codemie.service.external_agent import kinds
from codemie.service.external_agent.kinds import (
    ExternalAgentKind,
    UnregisteredAssistantKind,
    config_owners,
    kind_for_field,
    kind_of,
    register,
    reserved_config_values,
)

FIELD = "test_config"
EXTERNAL_TYPE = "test_external"


@pytest.fixture(autouse=True)
def reserved(monkeypatch):
    """A test-only reserved config field and external assistant type, as a product that owns a kind would add."""
    monkeypatch.setattr(kinds, "RESERVED_CONFIG_FIELDS", (FIELD,))
    monkeypatch.setattr(kinds, "_EXTERNAL_VALUES", frozenset({EXTERNAL_TYPE}))


def _kind(name: str = "test_kind", **hooks) -> ExternalAgentKind:
    return ExternalAgentKind(name=name, runs_on=frozenset(), reason="test_reason", **hooks)


def _configured(name: str = "test_kind", reason: str = "test_reason") -> ExternalAgentKind:
    return ExternalAgentKind(
        name=name,
        runs_on=frozenset(),
        reason=reason,
        config_field=FIELD,
        check_settings=lambda assistant, user, project: None,
        setting_ids=lambda assistant: [],
    )


def test_every_assistant_type_but_codeminion_is_assistant_owned():
    assert set(ASSISTANT_OWNED_TYPES) == set(AssistantType) - {AssistantType.CODEMINION}


def test_only_the_codeminion_config_field_is_reserved():
    assert RESERVED_CONFIG_FIELDS == ("codeminion",)


def test_register_refuses_a_config_field_that_is_not_reserved(kind_registry):
    kind = ExternalAgentKind(
        name="test_kind",
        runs_on=frozenset(),
        reason="r",
        config_field="toolkits",
        check_settings=lambda assistant, user, project: None,
        setting_ids=lambda assistant: [],
    )

    with pytest.raises(ValueError, match="toolkits"):
        register(kind)

    assert "test_kind" not in kind_registry


@pytest.mark.parametrize("missing", ["check_settings", "setting_ids"])
def test_register_refuses_a_config_field_without_settings_hooks(kind_registry, missing):
    hooks = {"check_settings": lambda assistant, user, project: None, "setting_ids": lambda assistant: []}
    hooks.pop(missing)

    with pytest.raises(ValueError, match=missing):
        register(_kind(config_field=FIELD, **hooks))

    assert "test_kind" not in kind_registry


def test_register_accepts_a_kind_without_config_field(kind_registry):
    register(_kind())

    assert kind_of(SimpleNamespace(type="test_kind")).reason == "test_reason"


def test_registering_a_name_again_replaces_the_entry(kind_registry):
    register(_configured(reason="first"))
    register(_configured(reason="second"))

    assert kind_of(SimpleNamespace(type="test_kind")).reason == "second"
    assert [name for name in kind_registry if name == "test_kind"] == ["test_kind"]


def test_a2a_is_registered_without_any_registration():
    assert kind_of(SimpleNamespace(type=AssistantType.A2A)).name == AssistantType.A2A.value


@pytest.mark.parametrize("assistant_type", sorted(ASSISTANT_OWNED_TYPES - {AssistantType.A2A}))
def test_kind_of_is_none_for_assistant_owned_types(empty_registry, assistant_type):
    assert kind_of(SimpleNamespace(type=assistant_type)) is None
    assert kind_of(SimpleNamespace(type=assistant_type.value)) is None


def test_kind_of_an_external_row_with_an_empty_registry_raises_500(empty_registry):
    with patch.object(kinds, "logger") as logger:
        with pytest.raises(UnregisteredAssistantKind) as exc_info:
            kind_of(SimpleNamespace(type=EXTERNAL_TYPE, id="a-1"))

    assert exc_info.value.code == 500
    assert isinstance(exc_info.value, ExtendedHTTPException)
    assert not isinstance(exc_info.value, ValueError)
    logger.error.assert_called_once()


def test_kind_for_field_finds_the_owner(empty_registry):
    register(_configured())

    assert kind_for_field(FIELD).name == "test_kind"


def test_kind_for_field_without_owner_raises_500(empty_registry):
    with patch.object(kinds, "logger") as logger:
        with pytest.raises(UnregisteredAssistantKind) as exc_info:
            kind_for_field(FIELD)

    assert exc_info.value.code == 500
    logger.error.assert_called_once()


def test_config_owners_of_a_filled_field_without_owner_raises_500(empty_registry):
    with patch.object(kinds, "logger") as logger:
        with pytest.raises(UnregisteredAssistantKind):
            config_owners(SimpleNamespace(**{FIELD: {"any": "config"}}))

    logger.error.assert_called_once()


def test_config_owners_ignores_an_empty_field(empty_registry):
    assert config_owners(SimpleNamespace(**{FIELD: None})) == []


def test_reserved_config_values_never_drops_a_value_without_owner(empty_registry):
    with patch.object(kinds, "logger"):
        with pytest.raises(UnregisteredAssistantKind):
            reserved_config_values(lambda field: {"any": "config"})

    assert reserved_config_values(lambda field: None) == {FIELD: None}


def test_reserved_config_values_reads_an_owned_field(empty_registry):
    register(_configured())

    assert reserved_config_values(lambda field: {"field": field}) == {FIELD: {"field": FIELD}}
