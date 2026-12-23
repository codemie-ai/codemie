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

import pytest

from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from tests.codemie_acs.conftest import RUN_EPOCH, RUN_ID, STALE_DATABASE_PATTERN, _clone_counter
from tests.codemie_acs.sql_catalog import catalog_of_sources, describe, differences

SOURCE_DATABASE = f"acs_t_{RUN_EPOCH}_{RUN_ID}_{next(_clone_counter)}"


@pytest.fixture
def source_database(acs_template_database):
    with catalog_of_sources(acs_template_database, SOURCE_DATABASE, config.DEFAULT_DB_SCHEMA) as catalog:
        yield catalog


def test_the_migrated_acs_objects_agree_with_the_models_and_the_sql_sources(source_database):
    with PostgresClient.get_engine().connect() as connection:
        migrated = describe(connection, config.DEFAULT_DB_SCHEMA)

    assert source_database["tables"]
    assert source_database["enums"]
    assert source_database["functions"]
    assert source_database["triggers"]
    assert differences(migrated, source_database) == {}


def test_a_leaked_source_database_is_dropped_as_stale():
    assert STALE_DATABASE_PATTERN.fullmatch(SOURCE_DATABASE)
