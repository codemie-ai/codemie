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

"""Opt-in A6 stand check (AC12): the audit trail is strict, complete and free of secrets.

Skipped unless every variable below is set (prefix INTEGRATION_GATEWAY_IT_):
  AUDIT_DSN               DSN of the backend database (`postgresql://...`); rows are read with it and the
                          `integration_gateway_audit` table is locked with it to make the store unwritable
  E5_URL, CLIENT_CERT, CLIENT_KEY   internal mTLS listener (also serves POST /v1/integration-gateway/alerts)
  API_ROUTE, USER_PATH    a read route and path (`GET /i/<host>[:port]/api/v4/user`) the session below may release for
  GIT_ROUTE, GIT_REPO_PATH   a git route and a repository path on it (`/i/<host>[:port]/<group>/<repo>.git`, route `i`)
  ROUTE_WRITE, WRITE_PATH a route and path of an auto-approved write; WRITE_METHOD (default POST)
  PAT_SESSION_TOKEN       sandbox token of a live session that may release credentials
  REVOKED_SESSION_TOKEN   sandbox token of a revoked session (the deny)
  LOG_PODS                comma-separated pods whose logs the leak scan reads with `kubectl logs --all-containers`:
                          backend, gateway and sandbox pods (`pod` or `namespace/pod`)
Optional: CA_PATH, KUBE_NAMESPACE (for pods given without a namespace).

Checks, in file order (the leak scan uses what the earlier ones released and sent):
  1. a read, an auto-approved write and a deny leave `release`, `allow`+`release` and `deny` rows by request id;
  2. with the table held under ACCESS EXCLUSIVE, an allowable request is 403 with no Authorization header;
  3. a posted alert lands as an `alert` row;
  4. no released secret, `oauth2:<secret>` base64, caller token or caller-supplied `private_token` value appears in
     the pods' logs or in any audit row of this run.
Run with `-n 0` (the checks share state in file order). Once enabled, a different answer FAILS the check. Secrets are never printed: failures name only the needle kind.
"""

from __future__ import annotations

import base64
import json
import secrets
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

import httpx
import psycopg
import pytest

from tests.codemie.rest_api.integration_gateway_stand.stand import (
    E5_PATH,
    deny_reason,
    e5_client,
    env,
    skip_unless,
)

_REQUIRED = (
    "AUDIT_DSN",
    "E5_URL",
    "CLIENT_CERT",
    "CLIENT_KEY",
    "API_ROUTE",
    "USER_PATH",
    "GIT_ROUTE",
    "GIT_REPO_PATH",
    "ROUTE_WRITE",
    "WRITE_PATH",
    "PAT_SESSION_TOKEN",
    "REVOKED_SESSION_TOKEN",
    "LOG_PODS",
)

pytestmark = [skip_unless(_REQUIRED)]

ALERTS_PATH = "/v1/integration-gateway/alerts"
_TABLE = "integration_gateway_audit"


@dataclass
class Run:
    """What the checks share: this run's request ids, and the values the leak scan must not find."""

    tag: str = field(default_factory=lambda: secrets.token_hex(6))
    request_ids: list[str] = field(default_factory=list)
    released: list[str] = field(default_factory=list)
    private_token: str = field(default_factory=lambda: secrets.token_hex(20))

    def request_id(self, name: str) -> str:
        request_id = f"a6-{self.tag}-{name}"
        self.request_ids.append(request_id)
        return request_id


@pytest.fixture(scope="module")
def run() -> Run:
    return Run()


def _dsn() -> str:
    """The DSN without a SQLAlchemy driver suffix (`postgresql+psycopg://` -> `postgresql://`)."""
    scheme, sep, rest = env("AUDIT_DSN").partition("://")
    return scheme.split("+", 1)[0] + sep + rest


@pytest.fixture
def db() -> Iterator[psycopg.Connection]:
    with psycopg.connect(_dsn(), autocommit=True, connect_timeout=10) as connection:
        yield connection


def _call(
    client: httpx.Client, token: str, *, route: str, path: str, request_id: str, method: str = "GET"
) -> httpx.Response:
    """An E5 call like `e5_call`, with a chosen request id; `path` may carry a query string."""
    headers = {
        "x-codemie-route": route,
        "x-codemie-orig-path": path,
        "x-codemie-orig-method": method,
        "x-codemie-caller-token": token,
        "x-request-id": request_id,
    }
    return client.post(E5_PATH, headers=headers)


def _decisions(db: psycopg.Connection, request_id: str) -> list[str]:
    """Decisions stored for a request id, in write order; polled briefly for a sink that lags the answer."""
    found: list[str] = []
    for _ in range(10):
        rows = db.execute(
            f"SELECT decision FROM {_TABLE} WHERE request_id = %s ORDER BY time, id",  # noqa: S608 - constant name
            (request_id,),
        ).fetchall()
        found = [row[0] for row in rows]
        if found:
            break
        time.sleep(0.5)
    return found


def _remember_release(run: Run, response: httpx.Response) -> None:
    """Record the released credential, and the secret inside it, as leak-scan needles (never printed)."""
    value = response.headers.get("authorization", "")
    assert value, "an allow answer carried no Authorization header"
    run.released.append(value)
    head, _, credential = value.partition(" ")
    if head.lower() == "basic":
        try:
            _user, _, password = base64.b64decode(credential).decode().partition(":")
        except ValueError:
            return
        run.released.extend([credential, password] if password else [credential])
        if password:
            run.released.append(base64.b64encode(f"oauth2:{password}".encode()).decode())
    else:
        run.released.append(credential)
        run.released.append(base64.b64encode(f"oauth2:{credential}".encode()).decode())


def test_a6_rows_for_a_read_a_write_and_a_deny(run: Run, db: psycopg.Connection) -> None:
    token = env("PAT_SESSION_TOKEN")
    read_id, write_id, deny_id = run.request_id("read"), run.request_id("write"), run.request_id("deny")
    with e5_client() as client:
        read = _call(client, token, route=env("API_ROUTE"), path=env("USER_PATH"), request_id=read_id)
        write = _call(
            client,
            token,
            route=env("ROUTE_WRITE"),
            path=env("WRITE_PATH"),
            request_id=write_id,
            method=env("WRITE_METHOD") or "POST",
        )
        denied = _call(
            client, env("REVOKED_SESSION_TOKEN"), route=env("API_ROUTE"), path=env("USER_PATH"), request_id=deny_id
        )
    assert read.status_code == 200, f"read answered {read.status_code}"
    assert write.status_code == 200, f"write answered {write.status_code}"
    assert denied.status_code == 403, f"deny answered {denied.status_code}"
    assert "authorization" not in denied.headers, "the deny returned a credential"
    _remember_release(run, read)
    _remember_release(run, write)

    assert _decisions(db, read_id) == ["release"], "read rows"
    assert sorted(_decisions(db, write_id)) == ["allow", "release"], "write rows"
    assert _decisions(db, deny_id) == ["deny"], "deny rows"


def test_a6_unwritable_store_denies_an_allowable_request(run: Run, db: psycopg.Connection) -> None:
    locked_id = run.request_id("locked")
    holder = psycopg.connect(_dsn(), connect_timeout=10)  # a transaction stays open until rollback
    try:
        holder.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")  # noqa: S608 - constant name
        with e5_client() as client:
            response = _call(
                client, env("PAT_SESSION_TOKEN"), route=env("API_ROUTE"), path=env("USER_PATH"), request_id=locked_id
            )
        assert response.status_code == 403, f"answered {response.status_code} with the store locked"
        assert "authorization" not in response.headers, "a credential was returned with the store locked"
        assert deny_reason(response) == "internal", f"reason {deny_reason(response)!r}"
    finally:
        holder.rollback()
        holder.close()
    # The release row of the refused request must not exist: nothing was released.
    assert "release" not in _decisions(db, locked_id)


def test_a6_posted_alert_lands_as_an_alert_row(run: Run, db: psycopg.Connection) -> None:
    alert_id = run.request_id("alert")
    body = {
        "alerts": [
            {
                "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "platform": "stand",
                "kind": "a6-stand",
                "destination": "https://example.invalid/a6",
                "request_id": alert_id,
            }
        ]
    }
    with e5_client() as client:
        response = client.post(ALERTS_PATH, json=body)
    assert response.status_code == 202, f"alerts answered {response.status_code}"
    assert _decisions(db, alert_id) == ["alert"], "alert rows"


def _pod_logs(pod: str) -> str:
    namespace, _, name = pod.rpartition("/")
    namespace = namespace or env("KUBE_NAMESPACE")
    result = subprocess.run(  # noqa: S603 - fixed kubectl argv; pod names come from the stand variables
        ["kubectl", "logs", name, "--all-containers=true", *(["--namespace", namespace] if namespace else [])],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"kubectl logs {pod} exited {result.returncode}"
    return result.stdout


def test_a6_leak_scan_finds_no_secret_in_logs_or_audit_rows(run: Run, db: psycopg.Connection) -> None:
    # A caller-supplied private_token on a git request: the gateway must refuse it without echoing the value.
    git_id = run.request_id("git-private-token")
    path = f"{env('GIT_REPO_PATH')}/info/refs?service=git-upload-pack&private_token={run.private_token}"
    with e5_client() as client:
        response = _call(client, env("PAT_SESSION_TOKEN"), route=env("GIT_ROUTE"), path=path, request_id=git_id)
    assert response.status_code == 403, f"git request with private_token answered {response.status_code}"
    assert "authorization" not in response.headers, "a credential was returned for a private_token request"

    needles = {
        "released credential": [value for value in run.released if value],
        "caller token": [env("PAT_SESSION_TOKEN"), env("REVOKED_SESSION_TOKEN")],
        "private_token": [run.private_token],
    }
    assert needles["released credential"], "no released credential was recorded: run the first check"

    rows = db.execute(
        f"SELECT to_jsonb(t)::text FROM {_TABLE} t WHERE request_id = ANY(%s)",  # noqa: S608 - constant name
        (run.request_ids,),
    ).fetchall()
    assert rows, "no audit rows were found for this run"
    sources = {"audit rows": json.dumps([row[0] for row in rows])}
    for pod in (name.strip() for name in env("LOG_PODS").split(",") if name.strip()):
        sources[f"logs of {pod}"] = _pod_logs(pod)

    leaks = [
        f"{kind} in {where}"
        for where, text in sources.items()
        for kind, values in needles.items()
        if any(value in text for value in values)
    ]
    assert not leaks, f"leaked: {leaks}"
