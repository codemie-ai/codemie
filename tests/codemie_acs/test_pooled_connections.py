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

from datetime import timedelta

from codemie.clients.postgres import PostgresClient
from codemie_acs.service.history_digest import history_digest_job
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.registry import shipped_registry
from codemie_acs.service.registry.sync import sync
from tests.codemie_acs.write_rows import deny_override, request_context, run_write, seed_world


def test_the_sync_the_digest_and_a_write_keep_the_default_isolation_of_their_pooled_connection(sync_engine):
    engine = PostgresClient.get_engine()

    sync(shipped_registry())
    history_digest_job(engine, timedelta(0))
    seed_world(sync_engine, AcsMode.ENFORCE)
    with request_context():
        run_write(deny_override())

    assert engine.pool.checkedin() == 1
    with engine.connect() as connection:
        assert connection.connection.dbapi_connection.isolation_level is None
