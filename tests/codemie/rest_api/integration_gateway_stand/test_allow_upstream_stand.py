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

"""Opt-in stand check for an `allow` catalogue row: the upstream receives no credential from the caller.

This check must pass on the stand before any `allow` row ships in the catalogue.

Skipped unless every variable below is set (prefix INTEGRATION_GATEWAY_IT_). The stand must provide:
  - a catalogue `allow` row (fixed row, https `upstream`) whose upstream host is an ECHO upstream, and
  - that echo upstream: it answers JSON {"headers": {<lower-case header name>: <value>, ...}} listing every request
    header it received.
Variables:
  ECHO_ALLOW_URL          base URL of the gateway listener A-int that serves the `allow` row
  ECHO_ALLOW_PATH         a read path on it in the host form `/i/<host>[:port]/<path as in the real address>`, where the
                          host is the echo upstream of the `allow` row
  ECHO_ALLOW_ROUTE        the route id of that row, for the E5 answer check
  E5_URL, CLIENT_CERT, CLIENT_KEY   internal mTLS listener
  ALLOW_SESSION_TOKEN     sandbox token of a live session
Optional: CA_PATH.

Checks:
  1. E5 answers a read on the `allow` row with kind `allow` and no `Authorization` header;
  2. a read through the gateway carrying the caller's `Authorization`, `PRIVATE-TOKEN`, `JOB-TOKEN`, `Cookie`,
     `Proxy-Authorization` and its own `x-codemie-caller-token` reaches the echo upstream with none of them: the
     gateway removes them on `/i/` (the caller token it sends to authz goes no further), and an `allow` answer adds no
     credential, so the upstream sees no `Authorization` at all.
Once enabled, a different answer FAILS the check; none skips. Credentials are never printed: failure messages carry
header names and status codes only.

Run: INTEGRATION_GATEWAY_IT_...=... poetry run pytest tests/codemie/rest_api/integration_gateway_stand/test_allow_upstream_stand.py -n 0 -q -rs
"""

from __future__ import annotations

import secrets

from tests.codemie.rest_api.integration_gateway_stand.stand import (
    bearer,
    e5_call,
    e5_client,
    env,
    public_client,
    skip_unless,
)

_REQUIRED = (
    "ECHO_ALLOW_URL",
    "ECHO_ALLOW_PATH",
    "ECHO_ALLOW_ROUTE",
    "E5_URL",
    "CLIENT_CERT",
    "CLIENT_KEY",
    "ALLOW_SESSION_TOKEN",
)

pytestmark = [skip_unless(_REQUIRED)]

_CALLER_CREDENTIAL_HEADERS = (
    "authorization",
    "private-token",
    "job-token",
    "cookie",
    "proxy-authorization",
    "x-codemie-caller-token",
)


def test_e5_allow_answer_carries_no_authorization() -> None:
    with e5_client() as client:
        response = e5_call(
            client, env("ALLOW_SESSION_TOKEN"), route=env("ECHO_ALLOW_ROUTE"), path=env("ECHO_ALLOW_PATH")
        )
    assert response.status_code == 200, f"E5 answered {response.status_code} for the allow row"
    assert "authorization" not in response.headers, "the allow answer carried an Authorization header"


def test_allow_row_upstream_receives_no_caller_credential() -> None:
    marker = secrets.token_hex(8)
    headers = {
        **bearer(env("ALLOW_SESSION_TOKEN")),
        "PRIVATE-TOKEN": marker,
        "JOB-TOKEN": marker,
        "Cookie": f"session={marker}",
        "Proxy-Authorization": f"Basic {marker}",
        "x-codemie-caller-token": marker,
    }
    with public_client() as client:
        response = client.get(env("ECHO_ALLOW_URL") + env("ECHO_ALLOW_PATH"), headers=headers)
    assert response.status_code == 200, f"the echo upstream answered {response.status_code} through the allow row"
    received = {str(name).lower() for name in (response.json().get("headers") or {})}
    leaked = [name for name in _CALLER_CREDENTIAL_HEADERS if name in received]
    assert not leaked, f"the upstream received caller credential headers: {leaked}"
