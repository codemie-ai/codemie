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

from alembic import command
from sqlalchemy import Engine, text

from codemie.configs import config
from tests.codemie_acs.migration_steps import migrate, migration_module

ID_HASH_MIGRATION = "acs_id_hash_indexes"
NEW_INDEXES = {
    ("acs_object", "acs_object_id_hash_ix", "hash", True, "id"),
    ("acs_grant", "acs_grant_object_id_hash_ix", "hash", True, "object_id"),
    ("assistants", "acs_assistants_id_hash", "hash", True, "id"),
}
INDEXES = text(
    "SELECT t.relname, i.relname, a.amname, x.indisvalid, pg_get_indexdef(x.indexrelid, 1, true) "
    "FROM pg_index x "
    "JOIN pg_class i ON i.oid = x.indexrelid "
    "JOIN pg_class t ON t.oid = x.indrelid "
    "JOIN pg_namespace n ON n.oid = t.relnamespace "
    "JOIN pg_am a ON a.oid = i.relam "
    "WHERE n.nspname = :s AND t.relname IN ('acs_object', 'acs_grant', 'assistants')"
)


def _indexes(engine: Engine) -> set[tuple]:
    with engine.connect() as connection:
        return {tuple(row) for row in connection.execute(INDEXES, {"s": config.DEFAULT_DB_SCHEMA})}


def test_upgrade_builds_valid_id_hash_indexes_and_downgrade_drops_only_them(sync_engine):
    assert _indexes(sync_engine) >= NEW_INDEXES

    module = migration_module(ID_HASH_MIGRATION)
    migrate(command.downgrade, module.revision)
    before = _indexes(sync_engine)
    migrate(command.downgrade, module.down_revision)
    after = _indexes(sync_engine)

    assert before - after == NEW_INDEXES
    assert after <= before
    assert {"assistants_pkey", "ix_assistants_id", "acs_object_pkey", "acs_grant_pkey"} <= {row[1] for row in after}
