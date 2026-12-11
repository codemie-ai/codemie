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

"""Opt-in A7 stand check (AC11): after a session is revoked, reads and writes through the gateway are denied.

Skipped unless every variable below is set (prefix INTEGRATION_GATEWAY_IT_):
  API_URL                 main-app base URL (hosts POST /v1/admin/codeminions/sessions/{id}/revoke)
  ADMIN_TOKEN             admin bearer token for the revoke route
  SESSION_ID              id of a live CodeMinions session
  SESSION_TOKEN           the caller (sandbox) token of that session
  INT_URL                 base URL of the gateway listener A-int
  READ_PATH, WRITE_PATH   a served read path and write path on A-int; WRITE_METHOD (default POST)
  E5_URL, CLIENT_CERT, CLIENT_KEY, ROUTE_READ, ROUTE_WRITE  internal listener and the route ids of those paths
Optional: CA_PATH. The test revokes the session: use a disposable one.

The LLM leg (AC12) is a second test with its own variables, so it never shares a session with the check above:
  LLM_SESSION_ID          id of a second disposable live session (revoked by the LLM test)
  LLM_TOKEN               the `codemie-llm` audience token of that session
  (API_URL, ADMIN_TOKEN, E5_URL, CLIENT_CERT, CLIENT_KEY as above; LLM_PATH, default `/models`, a cheap GET under
  the LLM proxy endpoints.) One successful call caches the LiteLLM key; after the revoke the next call is 401.
Optional gateway leg (AR-3): LLM_GATEWAY_URL, the base URL of the gateway's `a-llm` listener including the `llm`
  route prefix (for example `https://<gateway>/llm`). When set, the same calls are also sent through the gateway,
  which must route them to the backend: a call before the revoke succeeds and the call after it is 401.

After the revoke, the next read and the next write through the gateway must be 403 with reason `revoked`,
and the same direct E5 calls must be deny answers without an Authorization header (no credential upstream).
Once enabled, a different answer FAILS the check.
"""

from __future__ import annotations

import httpx

from tests.codemie.rest_api.integration_gateway_stand.stand import (
    bearer,
    deny_reason,
    e5_call,
    e5_client,
    env,
    public_client,
    skip_unless,
)

_LLM_REQUIRED = ("API_URL", "ADMIN_TOKEN", "LLM_SESSION_ID", "LLM_TOKEN", "E5_URL", "CLIENT_CERT", "CLIENT_KEY")
_LLM_PREFIX = "/v1/integration-gateway/llm"

_REQUIRED = (
    "API_URL",
    "ADMIN_TOKEN",
    "SESSION_ID",
    "SESSION_TOKEN",
    "INT_URL",
    "READ_PATH",
    "WRITE_PATH",
    "E5_URL",
    "CLIENT_CERT",
    "CLIENT_KEY",
    "ROUTE_READ",
    "ROUTE_WRITE",
)


def _assert_revoked(response: httpx.Response, what: str) -> None:
    assert response.status_code == 403, f"{what}: {response.status_code}"
    assert deny_reason(response) == "revoked", f"{what}: reason {deny_reason(response)!r}"
    assert "authorization" not in response.headers, f"{what}: a credential was returned"


@skip_unless(_REQUIRED)
def test_revoked_session_is_denied_on_read_and_write() -> None:
    write_method = env("WRITE_METHOD") or "POST"
    with httpx.Client(verify=env("CA_PATH") or True, timeout=10.0) as api:
        revoke = api.post(
            f"{env('API_URL')}/v1/admin/codeminions/sessions/{env('SESSION_ID')}/revoke",
            headers=bearer(env("ADMIN_TOKEN")),
        )
    assert revoke.status_code < 300, f"revoke answered {revoke.status_code}"

    headers = bearer(env("SESSION_TOKEN"))
    with public_client() as client:
        _assert_revoked(client.get(env("INT_URL") + env("READ_PATH"), headers=headers), "gateway read")
        _assert_revoked(
            client.request(write_method, env("INT_URL") + env("WRITE_PATH"), headers=headers), "gateway write"
        )

    with e5_client() as e5:
        _assert_revoked(e5_call(e5, env("SESSION_TOKEN"), route=env("ROUTE_READ"), path=env("READ_PATH")), "E5 read")
        _assert_revoked(
            e5_call(e5, env("SESSION_TOKEN"), route=env("ROUTE_WRITE"), path=env("WRITE_PATH"), method=write_method),
            "E5 write",
        )


@skip_unless(_LLM_REQUIRED)
def test_revoked_session_is_denied_on_the_llm_path() -> None:
    path = env("LLM_PATH") or "/models"
    llm_path = _LLM_PREFIX + path
    gateway_url = env("LLM_GATEWAY_URL")
    headers = bearer(env("LLM_TOKEN"))
    with e5_client() as e5, public_client() as gateway:
        first = e5.get(llm_path, headers=headers)
        assert first.status_code < 300, f"first LLM call answered {first.status_code}"
        if gateway_url:
            through = gateway.get(gateway_url + path, headers=headers)
            assert through.status_code < 300, f"first LLM call through the gateway answered {through.status_code}"

        with httpx.Client(verify=env("CA_PATH") or True, timeout=10.0) as api:
            revoke = api.post(
                f"{env('API_URL')}/v1/admin/codeminions/sessions/{env('LLM_SESSION_ID')}/revoke",
                headers=bearer(env("ADMIN_TOKEN")),
            )
        assert revoke.status_code < 300, f"revoke answered {revoke.status_code}"

        after = e5.get(llm_path, headers=headers)
        after_gateway = gateway.get(gateway_url + path, headers=headers) if gateway_url else None
    assert after.status_code == 401, f"LLM call after revoke: {after.status_code}"
    if after_gateway is not None:
        assert (
            after_gateway.status_code == 401
        ), f"LLM call through the gateway after revoke: {after_gateway.status_code}"
