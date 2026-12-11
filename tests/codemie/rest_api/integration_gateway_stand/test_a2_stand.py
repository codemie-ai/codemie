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

"""Opt-in A2 stand checks (AC10, backend and gateway side) and the E5 latency measurement.

Skipped unless every variable below is set (prefix INTEGRATION_GATEWAY_IT_):
  INT_URL, LLM_URL        base URLs of the gateway listeners A-int and A-llm
  INT_PATH, LLM_PATH      one served path on each listener (a catalogue route)
  E5_URL                  base URL of the internal mTLS listener
  CLIENT_CERT, CLIENT_KEY gateway client certificate for the internal listener
  ROUTE                   the x-codemie-route value matching INT_PATH
  INGRESS_URL             ingress base URL (nothing of the gateway may answer there)
  TOKEN_ISSUER            iss claim for runtime-forged tokens
  TOKEN_AUD_INT, TOKEN_AUD_LLM  audiences of A-int and A-llm
  INT_TOKEN, LLM_TOKEN    valid tokens issued by the stand for the two audiences
  NON_EGRESS_PROXY        URL of a proxy that exits from a pod outside the egress
  SANDBOX_TOKEN           a valid sandbox token, sent through NON_EGRESS_PROXY (FAILS when A-int serves it)
Optional: CA_PATH (stand CA bundle).

p99 (spec item 9): E5 calls are timed as client round trips over mTLS against the internal listener (P99_CALLS calls,
default 200). A round trip is an upper bound on the server-side decision time, so passing it proves the 20 ms target.
No timing header is read from the E5 answer and no log is scraped; concurrent main-app load is A11 and out of scope.
The p99 is recorded as the pytest property e5_p99_ms and asserted <= 20 ms only when
INTEGRATION_GATEWAY_IT_ASSERT_P99 is set. With API_ROUTE, API_PATH, PAT_SESSION_TOKEN and OAUTH_SESSION_TOKEN also set,
the same is measured on an allow route for a PAT and a GitLab OAuth setting (e5_allow_pat_p99_ms,
e5_allow_oauth_p99_ms), and once for CONCURRENCY (default 10) concurrent calls on one key (e5_allow_concurrent_p99_ms).

Run: INTEGRATION_GATEWAY_IT_...=... poetry run pytest tests/codemie/rest_api/integration_gateway_stand -n 0 -q -rs
Once enabled, a check FAILS when the stand answers differently; it never skips on a mismatch.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from tests.codemie.rest_api.integration_gateway_stand.stand import (
    bearer,
    deny_reason,
    e5_call,
    e5_client,
    env,
    forged_token,
    missing,
    p99,
    public_client,
    skip_unless,
    timed,
)

_REQUIRED = (
    "INT_URL",
    "LLM_URL",
    "INT_PATH",
    "LLM_PATH",
    "E5_URL",
    "CLIENT_CERT",
    "CLIENT_KEY",
    "ROUTE",
    "INGRESS_URL",
    "TOKEN_ISSUER",
    "TOKEN_AUD_INT",
    "TOKEN_AUD_LLM",
    "INT_TOKEN",
    "LLM_TOKEN",
    "NON_EGRESS_PROXY",
    "SANDBOX_TOKEN",
)

# The allow-route p99 (slice 2b) also needs a released credential: a PAT and a GitLab OAuth session token.
_RELEASE_REQUIRED = ("API_ROUTE", "API_PATH", "PAT_SESSION_TOKEN", "OAUTH_SESSION_TOKEN")

pytestmark = [skip_unless(_REQUIRED)]

_P99_TARGET_MS = 20.0


def _listeners() -> list[tuple[str, str]]:
    return [(env("INT_URL"), env("INT_PATH")), (env("LLM_URL"), env("LLM_PATH"))]


def _bad_tokens() -> dict[str, dict[str, str]]:
    """Header sets with no, garbage, forged and expired tokens (forged ones are signed by a throwaway key)."""
    return {
        "none": {},
        "garbage": bearer("not-a-jwt"),
        "forged-int": bearer(forged_token(env("TOKEN_AUD_INT"))),
        "forged-llm": bearer(forged_token(env("TOKEN_AUD_LLM"))),
        "expired-int": bearer(forged_token(env("TOKEN_AUD_INT"), expired=True)),
        "expired-llm": bearer(forged_token(env("TOKEN_AUD_LLM"), expired=True)),
    }


@pytest.mark.parametrize("case", list(_bad_tokens()))
def test_invalid_token_is_401_on_both_listeners(case: str) -> None:
    headers = _bad_tokens()[case]
    with public_client() as client:
        for base, path in _listeners():
            response = client.get(base + path, headers=headers)
            assert response.status_code == 401, f"{case} on {base}: {response.status_code}"


def test_integrations_token_is_refused_on_llm_listener() -> None:
    with public_client() as client:
        response = client.get(env("LLM_URL") + env("LLM_PATH"), headers=bearer(env("INT_TOKEN")))
    assert response.status_code in (401, 403), response.status_code


def test_llm_audience_token_at_e5_is_invalid_caller() -> None:
    with e5_client() as client:
        response = e5_call(client, env("LLM_TOKEN"), route=env("ROUTE"), path=env("INT_PATH"))
    assert response.status_code == 403
    assert deny_reason(response) == "invalid_caller"


def test_sandbox_token_from_non_egress_pod_is_not_served() -> None:
    try:
        with public_client(proxy=env("NON_EGRESS_PROXY")) as client:
            response = client.get(env("INT_URL") + env("INT_PATH"), headers=bearer(env("SANDBOX_TOKEN")))
    except httpx.TransportError:
        return  # not reachable from the non-egress pod: not served
    assert response.status_code >= 400, f"A-int served a sandbox token from outside the egress: {response.status_code}"


@pytest.mark.parametrize("target", ["int", "llm", "internal"])
def test_nothing_answers_through_the_ingress(target: str) -> None:
    path = {"int": env("INT_PATH"), "llm": env("LLM_PATH"), "internal": "/v1/integration-gateway/authz"}[target]
    with public_client() as client:
        try:
            response = (
                client.post(env("INGRESS_URL") + path)
                if target == "internal"
                else client.get(env("INGRESS_URL") + path, headers=bearer(env("INT_TOKEN")))
            )
        except httpx.TransportError:
            return  # no connection: nothing answers
    assert response.status_code == 404, f"ingress answered {response.status_code} for {target}"


def _calls() -> int:
    return int(env("P99_CALLS") or 200)


def _record_p99(record_property: pytest.RecordProperty, name: str, samples: list[float]) -> None:
    value = p99(samples)
    record_property(f"{name}_p99_ms", round(value, 2))
    record_property(f"{name}_calls", len(samples))
    if env("ASSERT_P99"):
        assert value <= _P99_TARGET_MS, f"{name} p99 {value:.1f} ms exceeds {_P99_TARGET_MS} ms"


def test_e5_p99_latency(record_property: pytest.RecordProperty) -> None:
    with e5_client() as client:
        samples = [
            timed(lambda: e5_call(client, env("INT_TOKEN"), route=env("ROUTE"), path=env("INT_PATH")))[1]
            for _ in range(_calls())
        ]
    _record_p99(record_property, "e5", samples)


@pytest.mark.skipif(bool(missing(_RELEASE_REQUIRED)), reason="set the release variables to run")
@pytest.mark.parametrize("credential", ["pat", "oauth"])
def test_e5_p99_latency_on_an_allow_route(record_property: pytest.RecordProperty, credential: str) -> None:
    """Each call is an allow: the release (access checks, decrypt or TMS read) is inside every timed round trip."""
    token = env(f"{credential.upper()}_SESSION_TOKEN")
    samples: list[float] = []
    with e5_client() as client:
        for _ in range(_calls()):
            response, elapsed = timed(lambda: e5_call(client, token, route=env("API_ROUTE"), path=env("API_PATH")))
            assert response.status_code == 200, f"{credential} allow route answered {response.status_code}"
            samples.append(elapsed)
    _record_p99(record_property, f"e5_allow_{credential}", samples)


@pytest.mark.skipif(bool(missing(_RELEASE_REQUIRED)), reason="set the release variables to run")
def test_e5_p99_latency_concurrent_on_one_key(record_property: pytest.RecordProperty) -> None:
    """N concurrent allow calls for one setting and one user: the TMS single-flight is on the timed path."""
    concurrency = int(env("CONCURRENCY") or 10)

    def one() -> tuple[int, float]:
        with e5_client() as client:
            response, elapsed = timed(
                lambda: e5_call(client, env("OAUTH_SESSION_TOKEN"), route=env("API_ROUTE"), path=env("API_PATH"))
            )
        return response.status_code, elapsed

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(lambda _: one(), range(concurrency)))
    statuses = sorted({status for status, _ in results})
    assert statuses == [200], f"concurrent allow calls answered {statuses}"
    _record_p99(record_property, "e5_allow_concurrent", [elapsed for _, elapsed in results])
