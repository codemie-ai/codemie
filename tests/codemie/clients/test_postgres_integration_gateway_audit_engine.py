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

"""The gateway audit's async engine: a capped pool of its own, built once per process, off the application pool."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from codemie.clients import postgres
from codemie.clients.postgres import PostgresClient


@pytest.fixture
def create_async_engine():
    factory = MagicMock(side_effect=lambda **kwargs: MagicMock(name="engine"))
    with (
        patch.object(postgres, "create_async_engine", factory),
        patch.object(postgres.atexit, "register"),
        patch.object(postgres, "_register_audit_listeners"),
        patch.object(postgres.config, "PG_IAM_AUTH_PROVIDER", ""),
        patch.dict(PostgresClient._async_engines, clear=True),
        patch.dict(PostgresClient._dedicated_async_engines, clear=True),
    ):
        yield factory


def test_the_audit_engine_takes_its_pool_size_and_timeout_from_the_caller(create_async_engine):
    engine = PostgresClient.get_integration_gateway_audit_async_engine(pool_size=10, pool_timeout=4.0)

    assert engine is not PostgresClient.get_async_engine()
    options = create_async_engine.call_args_list[0].kwargs
    assert (options["pool_size"], options["pool_timeout"], options["max_overflow"]) == (10, 4.0, 0)
    postgres.atexit.register.assert_any_call(PostgresClient.cleanup_dedicated_async_engines)


def test_the_audit_engine_is_built_once_per_process(create_async_engine):
    first = PostgresClient.get_integration_gateway_audit_async_engine(pool_size=10, pool_timeout=4.0)

    assert PostgresClient.get_integration_gateway_audit_async_engine(pool_size=10, pool_timeout=4.0) is first
    create_async_engine.assert_called_once()


def test_two_names_get_separate_engines_and_the_same_name_reuses_its_own(create_async_engine):
    first = PostgresClient.dedicated_async_engine("first", pool_size=3, pool_timeout=1.0)
    second = PostgresClient.dedicated_async_engine("second", pool_size=5, pool_timeout=2.0, hide_parameters=True)

    assert first is not second
    assert PostgresClient.dedicated_async_engine("first", pool_size=99, pool_timeout=9.0) is first
    assert create_async_engine.call_count == 2
    assert create_async_engine.call_args_list[1].kwargs["hide_parameters"] is True


def test_a_different_process_gets_a_fresh_engine_and_cleanup_disposes_only_its_own(create_async_engine):
    with patch.object(postgres.os, "getpid", return_value=1001):
        parent = PostgresClient.dedicated_async_engine("audit", pool_size=3, pool_timeout=1.0)
    with patch.object(postgres.os, "getpid", return_value=1002):
        child = PostgresClient.dedicated_async_engine("audit", pool_size=3, pool_timeout=1.0)
        PostgresClient.cleanup_dedicated_async_engines()

    assert child is not parent
    child.sync_engine.dispose.assert_called_once()
    parent.sync_engine.dispose.assert_not_called()
