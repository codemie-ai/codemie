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

"""Opt-in stand checks for credential release (slice 2b, AC10).

Skipped unless every variable below is set (prefix INTEGRATION_GATEWAY_IT_):
  INT_URL                 base URL of the gateway listener A-int
  E5_URL, E5_URL_2        internal mTLS listeners of two different backend pods
  CLIENT_CERT, CLIENT_KEY gateway client certificate for the internal listeners
  GIT_ROUTE, GIT_REPO_PATH   the git route id and a repository path on it (`/i/<host>[:port]/<group>/<repo>.git`, route `i`)
  API_ROUTE, USER_PATH    the GitLab API route id and the path of `GET /i/<host>[:port]/api/v4/user` on it
  PAT_SESSION_TOKEN       sandbox token of a live session whose work-phase setting is a GitLab PAT
  OAUTH_SESSION_TOKEN     sandbox token of a live session whose work-phase setting is GitLab OAuth (connected)
  UNKNOWN_ACTOR_TOKEN     valid sandbox token whose actor has no session
  REVOKED_SESSION_TOKEN   sandbox token of a revoked session
  NO_INTEGRATION_SESSION_TOKEN  sandbox token of a live session with no setting under the requested setting id
  ECHO_URL                base URL of a listener whose routes ECHO_GIT_ROUTE and ECHO_API_ROUTE lead to an echo
                          upstream answering JSON {"authorization": <the Authorization header it received>}
  ECHO_GIT_ROUTE, ECHO_GIT_PATH, ECHO_API_ROUTE, ECHO_API_PATH  echo route ids and a served path on each
  R1_SESSION_TOKEN        sandbox token of a GitLab OAuth session whose stored access token was expired before the run
  PODS                    comma-separated names of the backend pods behind E5_URL and E5_URL_2 (at least two); R1 reads
                          each pod's `integration gateway: token refresh lock=<mode>` start line with `kubectl logs`
                          and fails unless every pod reports `redis`
  REDIS_URL               the TMS Redis, also pinged from the runner
Optional: CA_PATH (stand CA bundle), CONCURRENCY (R1 request count, default 10, at least 10), KUBE_NAMESPACE (the pods'
namespace for kubectl, else the current context's).

Once enabled, every check FAILS when the stand answers differently, the echo one included; none skips.
Credentials are compared only by SHA-256 fingerprint; failure messages carry fingerprints, schemes and status codes.

Run: INTEGRATION_GATEWAY_IT_...=... poetry run pytest tests/codemie/rest_api/integration_gateway_stand -n 0 -q -rs
"""

from __future__ import annotations

import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest
import redis

from tests.codemie.rest_api.integration_gateway_stand.stand import (
    bearer,
    deny_reason,
    e5_call,
    e5_client,
    env,
    fingerprint,
    git_env,
    p99,
    pod_refresh_mode,
    public_client,
    scheme,
    skip_unless,
    timed,
)

_REQUIRED = (
    "INT_URL",
    "E5_URL",
    "E5_URL_2",
    "CLIENT_CERT",
    "CLIENT_KEY",
    "GIT_ROUTE",
    "GIT_REPO_PATH",
    "API_ROUTE",
    "USER_PATH",
    "PAT_SESSION_TOKEN",
    "OAUTH_SESSION_TOKEN",
    "UNKNOWN_ACTOR_TOKEN",
    "REVOKED_SESSION_TOKEN",
    "NO_INTEGRATION_SESSION_TOKEN",
    "ECHO_URL",
    "ECHO_GIT_ROUTE",
    "ECHO_GIT_PATH",
    "ECHO_API_ROUTE",
    "ECHO_API_PATH",
    "R1_SESSION_TOKEN",
    "PODS",
    "REDIS_URL",
)

pytestmark = [skip_unless(_REQUIRED)]

_CREDENTIALS = ["PAT", "OAUTH"]
_MIN_CONCURRENCY = 10


@pytest.mark.parametrize(
    ("token_name", "reason"),
    [
        ("UNKNOWN_ACTOR_TOKEN", "invalid_caller"),
        ("REVOKED_SESSION_TOKEN", "revoked"),
        ("NO_INTEGRATION_SESSION_TOKEN", "no_integration"),
    ],
)
def test_deny_carries_no_authorization(token_name: str, reason: str) -> None:
    with e5_client() as client:
        response = e5_call(client, env(token_name), route=env("API_ROUTE"), path=env("USER_PATH"))
    assert response.status_code == 403, f"{token_name}: {response.status_code}"
    assert deny_reason(response) == reason, f"{token_name}: reason {deny_reason(response)!r}"
    assert "authorization" not in response.headers, f"{token_name}: a credential was returned"
    with public_client() as client:
        through = client.get(env("INT_URL") + env("USER_PATH"), headers=bearer(env(token_name)))
    assert through.status_code == 403, f"{token_name} through the gateway: {through.status_code}"


@pytest.mark.parametrize("credential", _CREDENTIALS)
def test_api_user_through_the_gateway(credential: str) -> None:
    with public_client() as client:
        response = client.get(env("INT_URL") + env("USER_PATH"), headers=bearer(env(f"{credential}_SESSION_TOKEN")))
    assert response.status_code == 200, f"{credential}: GET /api/v4/user answered {response.status_code}"


@pytest.mark.parametrize("credential", _CREDENTIALS)
def test_git_clone_through_the_gateway(credential: str) -> None:
    with tempfile.TemporaryDirectory() as target:
        result = subprocess.run(  # noqa: S603 - fixed git argv; the token travels in the environment only
            ["git", "clone", "--depth", "1", "--quiet", env("INT_URL") + env("GIT_REPO_PATH"), target + "/repo"],
            env=git_env(env(f"{credential}_SESSION_TOKEN")),
            capture_output=True,
            timeout=120,
            check=False,
        )
    assert result.returncode == 0, f"{credential}: git clone exited {result.returncode}"


@pytest.mark.parametrize("credential", _CREDENTIALS)
@pytest.mark.parametrize(
    ("route", "path", "expected"),
    [("ECHO_GIT_ROUTE", "ECHO_GIT_PATH", "Basic"), ("ECHO_API_ROUTE", "ECHO_API_PATH", "Bearer")],
)
def test_echo_upstream_sees_the_e5_allow_value(credential: str, route: str, path: str, expected: str) -> None:
    token = env(f"{credential}_SESSION_TOKEN")
    with e5_client() as client:
        allow = e5_call(client, token, route=env(route), path=env(path))
    assert allow.status_code == 200, f"{credential} {route}: E5 answered {allow.status_code}"
    released = allow.headers.get("authorization", "")
    with public_client() as client:
        echoed = client.get(env("ECHO_URL") + env(path), headers=bearer(token))
    assert echoed.status_code == 200, f"{credential} {route}: echo answered {echoed.status_code}"
    seen = str(echoed.json().get("authorization") or "")
    assert scheme(seen) == expected, f"{credential} {route}: upstream scheme {scheme(seen)!r}"
    released_fp, seen_fp = fingerprint(released), fingerprint(seen)
    assert released_fp == seen_fp, f"{credential} {route}: upstream sha256 {seen_fp} != E5 allow sha256 {released_fp}"


def test_r1_concurrent_release_on_an_expired_oauth_token(record_property: pytest.RecordProperty) -> None:
    """R1: N concurrent releases across two pods all succeed through the TMS single-flight alone."""
    pod_names = [name.strip() for name in env("PODS").split(",") if name.strip()]
    assert len(pod_names) >= 2, "PODS must name at least two backend pods"
    modes = {pod: pod_refresh_mode(pod) for pod in pod_names}
    # The observed mode per pod goes into the report before any assertion on it.
    record_property("r1_mode", ",".join(f"{pod}={mode or 'missing'}" for pod, mode in modes.items()))
    assert all(mode is not None for mode in modes.values()), f"token refresh lock line missing: {modes}"
    assert set(modes.values()) == {"redis"}, f"TMS refresh mode is not redis on every pod: {modes}"
    assert redis.Redis.from_url(env("REDIS_URL"), socket_timeout=5).ping(), "TMS Redis is not reachable"
    concurrency = max(int(env("CONCURRENCY") or _MIN_CONCURRENCY), _MIN_CONCURRENCY)
    pods = (env("E5_URL"), env("E5_URL_2"))

    def one(index: int) -> tuple[int, float]:
        with e5_client(pods[index % 2]) as client:
            response, elapsed = timed(
                lambda: e5_call(client, env("R1_SESSION_TOKEN"), route=env("API_ROUTE"), path=env("USER_PATH"))
            )
        return response.status_code, elapsed

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(one, range(concurrency)))
    record_property("r1_requests", concurrency)
    record_property("r1_release_p99_ms", round(p99([elapsed for _, elapsed in results]), 2))
    statuses = [status for status, _ in results]
    assert statuses == [200] * concurrency, f"R1 answers: {sorted(set(statuses))}"
