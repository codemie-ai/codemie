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

import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch

import psycopg2
import pytest

DEV_SERVER_PATH = Path(__file__).with_name("dev_server.py")
URL = "postgresql://postgres:s3cret@localhost:5432/postgres"


@pytest.fixture
def dev_server():
    spec = importlib.util.spec_from_file_location("acs_dev_server", DEV_SERVER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _connection(version="170002", can_create_db=True):
    cursor = MagicMock()
    cursor.fetchone.side_effect = [(version,), (can_create_db,)]
    connection = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    return connection


@pytest.fixture
def connect(dev_server):
    with (
        patch.object(dev_server.PostgresClient, "_get_connection_string", return_value=URL),
        patch.object(dev_server.config, "PG_IAM_AUTH_PROVIDER", ""),
        patch.object(dev_server.psycopg2, "connect") as mocked,
    ):
        mocked.return_value = _connection()
        yield mocked


def test_usable_server_prints_the_url_and_hides_the_password(dev_server, connect, capsys):
    assert dev_server.main() == 0

    captured = capsys.readouterr()
    assert captured.out.strip() == URL
    assert captured.err.strip() == "[acs] using the dev PostgreSQL at localhost:5432/postgres"
    assert "s3cret" not in captured.err


def test_server_older_than_17_is_refused(dev_server, connect, capsys):
    connect.return_value = _connection(version="160015")

    assert dev_server.main() == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    lines = captured.err.strip().splitlines()
    assert len(lines) == 1
    assert "160015" in lines[0]
    assert "need 17" in lines[0]
    assert lines[0].endswith("starting postgres-test")
    assert "s3cret" not in captured.err


def test_role_without_createdb_is_refused(dev_server, connect, capsys):
    connect.return_value = _connection(can_create_db=False)

    assert dev_server.main() == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.strip().splitlines()) == 1


def test_unreachable_server_is_refused_with_one_line(dev_server, connect, capsys):
    connect.side_effect = psycopg2.OperationalError("connection refused for s3cret")

    assert dev_server.main() == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert len(captured.err.strip().splitlines()) == 1
    assert captured.err.startswith("[acs] ")
    assert "s3cret" not in captured.err


def test_iam_authentication_skips_the_dev_server_without_connecting(dev_server, connect, capsys):
    with patch.object(dev_server.config, "PG_IAM_AUTH_PROVIDER", "aws"):
        assert dev_server.main() == 1

    connect.assert_not_called()
    assert len(capsys.readouterr().err.strip().splitlines()) == 1


def test_connection_uses_a_two_second_timeout(dev_server, connect):
    dev_server.main()

    assert connect.call_args.kwargs["connect_timeout"] == 2
