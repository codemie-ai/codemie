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

"""Saving the public host groups setting end to end: validation, storage, audit and what the reader then serves."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from codemie.configs import component_resolution
from codemie.configs.customer_config import CustomerConfig
from codemie.configs.public_hosts import (
    PUBLIC_HOST_GROUPS_COMPONENT_ID,
    PUBLIC_HOST_GROUPS_FIELD,
    PublicHostGroupsReader,
)
from codemie.service import customer_config_service
from codemie.service.customer_config_service import reset_setting, save_setting

KEY = "CUSTOMER_CONFIG__FEATURES__CODEMINIONS"


@pytest.fixture(autouse=True)
def clean_snapshot():
    customer_config_service.override_cache.invalidate()
    yield
    customer_config_service.override_cache.invalidate()


@pytest.fixture
def audit():
    with patch.object(customer_config_service, "activity_event_repository") as repository:
        repository.async_insert = AsyncMock()
        with patch.object(customer_config_service, "get_async_session") as session:
            db_session = MagicMock()
            db_session.commit = AsyncMock()
            session.return_value.__aenter__.return_value = db_session
            yield repository


@pytest.fixture
def actor():
    user = MagicMock()
    user.id = "actor-1"
    user.email = "actor-1@example.com"
    user.name = "Actor One"
    return user


@pytest.fixture
def reader(tmp_path):
    path = tmp_path / "customer-config.yaml"
    path.write_text("components: []\npublic_host_groups: []\n")
    return PublicHostGroupsReader(path, [])


class _Store:
    """An in-memory stand-in for the dynamic config rows of this one key."""

    def __init__(self):
        self.value = None

    def patches(self):
        async def aget_by_key(key):
            return MagicMock(key=key, value=self.value) if self.value is not None else None

        async def aset(*, key, value, **_kwargs):
            self.value = value

        async def adelete(_key):
            had = self.value is not None
            self.value = None
            return had

        async def alist(_prefix):
            return [MagicMock(key=KEY, value=self.value)] if self.value is not None else []

        target = customer_config_service.DynamicConfigService
        return (
            patch.object(target, "aget_by_key", aget_by_key),
            patch.object(target, "aset", aset),
            patch.object(target, "adelete", adelete),
            patch.object(target, "alist_by_key_prefix", alist),
        )


@pytest.fixture
def store():
    store = _Store()
    patches = store.patches()
    for p in patches:
        p.start()
    yield store
    for p in patches:
        p.stop()


@pytest.mark.asyncio
async def test_a_valid_save_is_audited_once_and_reaches_the_reader(audit, actor, store, reader):
    await save_setting(
        PUBLIC_HOST_GROUPS_COMPONENT_ID, {PUBLIC_HOST_GROUPS_FIELD: "npm | NPM | registry.npmjs.org"}, actor
    )

    assert audit.async_insert.await_count == 1
    assert json.loads(store.value) == {PUBLIC_HOST_GROUPS_FIELD: "npm | NPM | registry.npmjs.org"}
    assert [g.id for g in reader.current()] == ["npm"]


@pytest.mark.asyncio
async def test_an_invalid_save_stores_nothing_audits_nothing_and_keeps_the_snapshot(audit, actor, store, reader):
    await save_setting(
        PUBLIC_HOST_GROUPS_COMPONENT_ID, {PUBLIC_HOST_GROUPS_FIELD: "npm | NPM | registry.npmjs.org"}, actor
    )
    audit.async_insert.reset_mock()
    before = dict(component_resolution.current_snapshot())

    with pytest.raises(customer_config_service.ExtendedHTTPException) as error:
        await save_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, {PUBLIC_HOST_GROUPS_FIELD: "npm | NPM | localhost"}, actor)

    assert error.value.code == 400
    assert json.loads(store.value) == {PUBLIC_HOST_GROUPS_FIELD: "npm | NPM | registry.npmjs.org"}
    audit.async_insert.assert_not_awaited()
    assert component_resolution.current_snapshot() == before


@pytest.mark.asyncio
async def test_a_reset_returns_the_reader_to_the_file(audit, actor, store, reader):
    await save_setting(
        PUBLIC_HOST_GROUPS_COMPONENT_ID, {PUBLIC_HOST_GROUPS_FIELD: "npm | NPM | registry.npmjs.org"}, actor
    )
    assert [g.id for g in reader.current()] == ["npm"]

    await reset_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, actor)

    assert reader.current() == []


_NPM = "npm | NPM | registry.npmjs.org"


@pytest.mark.asyncio
async def test_a_save_of_the_switch_alone_keeps_the_groups(audit, actor, store, reader):
    await save_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, {PUBLIC_HOST_GROUPS_FIELD: _NPM}, actor)

    await save_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, {"enabled": True}, actor)

    assert json.loads(store.value) == {PUBLIC_HOST_GROUPS_FIELD: _NPM, "enabled": True}
    assert [g.id for g in reader.current()] == ["npm"]


@pytest.mark.asyncio
async def test_a_save_of_the_groups_alone_keeps_the_switch(audit, actor, store, reader):
    await save_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, {"enabled": True}, actor)

    await save_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, {PUBLIC_HOST_GROUPS_FIELD: _NPM}, actor)

    assert json.loads(store.value) == {"enabled": True, PUBLIC_HOST_GROUPS_FIELD: _NPM}


@pytest.mark.asyncio
async def test_a_save_of_the_whole_block_stores_both_fields(audit, actor, store, reader):
    await save_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, {"enabled": False, PUBLIC_HOST_GROUPS_FIELD: _NPM}, actor)

    assert json.loads(store.value) == {"enabled": False, PUBLIC_HOST_GROUPS_FIELD: _NPM}


@pytest.mark.asyncio
async def test_a_partial_save_is_still_validated_and_an_empty_save_is_refused(audit, actor, store, reader):
    for payload in ({PUBLIC_HOST_GROUPS_FIELD: "npm | NPM | localhost"}, {"enabled": "yes"}, {}, {"other": 1}):
        with pytest.raises(customer_config_service.ExtendedHTTPException) as error:
            await save_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, payload, actor)
        assert error.value.code == 400

    assert store.value is None


@pytest.mark.asyncio
async def test_the_environment_override_still_wins_for_the_switch_after_a_groups_save(
    audit, actor, store, reader, tmp_path
):
    """The groups save stores no ``enabled``, so the switch follows YAML with FEATURE_CODEMINIONS laid over it."""
    path = tmp_path / "yaml-config.yaml"
    path.write_text("components:\n  - id: features:codeminions\n    settings:\n      enabled: false\n")
    with patch.dict("os.environ", {"FEATURE_CODEMINIONS": "true"}):
        loaded = CustomerConfig(config_path=str(path))
    yaml_component = next(c for c in loaded.components if c.id == PUBLIC_HOST_GROUPS_COMPONENT_ID)

    await save_setting(PUBLIC_HOST_GROUPS_COMPONENT_ID, {PUBLIC_HOST_GROUPS_FIELD: _NPM}, actor)
    stored = component_resolution.current_snapshot()[PUBLIC_HOST_GROUPS_COMPONENT_ID]

    assert "enabled" not in stored
    assert component_resolution.apply_override(yaml_component, stored).settings.enabled is True
