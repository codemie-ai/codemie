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

import json
import threading
import time

import pytest
from sqlalchemy import Engine, text

from codemie.configs import config
from codemie_acs.service.errors import RegistryWaitTimeoutError
from codemie_acs.service.registry import sync as registry_sync
from codemie_acs.service.registry.sync import wait

INSERT_REVISION = text("INSERT INTO acs_registry_revision (revision, synced_at) VALUES (:revision, now())")
RAISE_DELAY_SECONDS = 0.3
FAST_POLL_SECONDS = 0.05
SHORT_WAIT_SECONDS = 0.3
TIMEOUT_METRIC = "acs_registry_wait_timeout"
ESCAPED_METRIC_PREFIX = '{\\"metric_name\\"'


@pytest.fixture
def fast_poll(monkeypatch):
    monkeypatch.setattr(registry_sync, "POLL_INTERVAL_SECONDS", FAST_POLL_SECONDS)


def _write_revision(engine: Engine, revision: int) -> None:
    with engine.begin() as connection:
        connection.execute(INSERT_REVISION, {"revision": revision})


def _metric_names(records) -> list[str]:
    return [
        json.loads(json.loads(f'"{record.message}"'))["metric_name"]
        for record in records
        if record.message.startswith(ESCAPED_METRIC_PREFIX)
    ]


@pytest.mark.parametrize("database_revision", [1, 2])
def test_wait_returns_at_first_read_when_database_is_at_or_above(sync_engine, monkeypatch, database_revision):
    _write_revision(sync_engine, database_revision)
    monkeypatch.setattr(config, "ACS_REGISTRY_WAIT_SECONDS", 1)
    started = time.monotonic()

    wait(1)

    assert time.monotonic() - started < registry_sync.POLL_INTERVAL_SECONDS


def test_wait_returns_after_another_connection_raises_the_revision(sync_engine, fast_poll):
    def raise_revision() -> None:
        time.sleep(RAISE_DELAY_SECONDS)
        _write_revision(sync_engine, 2)

    writer = threading.Thread(target=raise_revision)
    started = time.monotonic()
    writer.start()
    try:
        wait(2)
    finally:
        writer.join()

    assert time.monotonic() - started >= RAISE_DELAY_SECONDS


@pytest.mark.parametrize(("database_revision", "label"), [(None, "none"), (1, "1")])
def test_wait_timeout_logs_alarms_and_raises(
    sync_engine, monkeypatch, fast_poll, captured_logs, database_revision, label
):
    if database_revision is not None:
        _write_revision(sync_engine, database_revision)
    monkeypatch.setattr(config, "ACS_REGISTRY_WAIT_SECONDS", SHORT_WAIT_SECONDS)
    started = time.monotonic()

    with pytest.raises(RegistryWaitTimeoutError) as raised:
        wait(2)

    assert time.monotonic() - started >= config.ACS_REGISTRY_WAIT_SECONDS
    assert (raised.value.revision, raised.value.database_revision) == (2, database_revision)
    assert f"acs_registry_wait_timeout: revision=2, database_revision={label}, domain=acs" in [
        record.message for record in captured_logs
    ]
    assert TIMEOUT_METRIC in _metric_names(captured_logs)
