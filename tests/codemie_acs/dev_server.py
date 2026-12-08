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

import sys
from contextlib import redirect_stdout

import psycopg2
from sqlalchemy.engine import make_url

with redirect_stdout(sys.stderr):
    from codemie.clients.postgres import PostgresClient
    from codemie.configs import config

MINIMUM_SERVER_VERSION_NUM = 170000
CONNECT_TIMEOUT_SECONDS = 2
FALLBACK = "starting postgres-test"


def _refuse(reason: str) -> int:
    sys.stderr.write(f"[acs] {reason}; {FALLBACK}\n")
    return 1


def _location(url: str) -> str:
    parsed = make_url(url)
    return f"{parsed.host}:{parsed.port}/{parsed.database}"


def main() -> int:
    if config.PG_IAM_AUTH_PROVIDER:
        return _refuse(f"the dev PostgreSQL uses {config.PG_IAM_AUTH_PROVIDER} IAM authentication")

    url = PostgresClient._get_connection_string()
    location = _location(url)
    try:
        connection = psycopg2.connect(url, connect_timeout=CONNECT_TIMEOUT_SECONDS)
    except psycopg2.Error as error:
        return _refuse(f"the dev PostgreSQL at {location} is not reachable ({type(error).__name__})")

    try:
        with connection.cursor() as cursor:
            cursor.execute("SHOW server_version_num")
            version_num = int(cursor.fetchone()[0])
            cursor.execute("SELECT rolcreatedb OR rolsuper FROM pg_roles WHERE rolname = current_user")
            can_create_database = bool(cursor.fetchone()[0])
    except psycopg2.Error as error:
        return _refuse(f"the dev PostgreSQL at {location} could not be queried ({type(error).__name__})")
    finally:
        connection.close()

    if version_num < MINIMUM_SERVER_VERSION_NUM:
        return _refuse(f"the dev PostgreSQL at {location} is {version_num}, the ACS tests need 17")
    if not can_create_database:
        return _refuse(f"the role on the dev PostgreSQL at {location} cannot create databases")

    sys.stderr.write(f"[acs] using the dev PostgreSQL at {location}\n")
    sys.stdout.write(f"{url}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
