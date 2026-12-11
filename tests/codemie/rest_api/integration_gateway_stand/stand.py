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

"""Shared helpers for the opt-in integration-gateway stand checks (variables, clients, runtime tokens).

Every variable is read from the environment; nothing is contacted unless a module's variables are all set.
Test keys and tokens are generated at runtime and never logged.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
import time
import uuid
from collections.abc import Callable

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec

PREFIX = "INTEGRATION_GATEWAY_IT_"
E5_PATH = "/v1/integration-gateway/authz"
# The line the gateway listener logs once at start (integration_gateway_listener.start_gateway_listener).
_REFRESH_MODE = re.compile(r"integration gateway: token refresh lock=(\w+)")


def env(name: str) -> str:
    return os.environ.get(PREFIX + name, "")


def missing(names: tuple[str, ...]) -> list[str]:
    return [PREFIX + n for n in names if not env(n)]


def skip_unless(names: tuple[str, ...]) -> pytest.MarkDecorator:
    absent = missing(names)
    return pytest.mark.skipif(bool(absent), reason="set " + ", ".join(PREFIX + n for n in names) + " to run")


def public_client(proxy: str | None = None) -> httpx.Client:
    """Client for the gateway listeners and the ingress; trusts the stand CA when given."""
    verify: str | bool = env("CA_PATH") or True
    return httpx.Client(verify=verify, proxy=proxy, timeout=10.0, follow_redirects=False)


def e5_client(base_url: str | None = None) -> httpx.Client:
    """Client for the internal listener (E5_URL unless given), presenting the gateway client certificate (mTLS)."""
    return httpx.Client(
        base_url=base_url or env("E5_URL"),
        verify=env("CA_PATH") or True,
        cert=(env("CLIENT_CERT"), env("CLIENT_KEY")),
        timeout=10.0,
    )


def e5_call(client: httpx.Client, token: str | None, *, route: str, path: str, method: str = "GET") -> httpx.Response:
    headers = {"x-codemie-route": route, "x-codemie-orig-path": path, "x-codemie-orig-method": method}
    if token is not None:
        headers["x-codemie-caller-token"] = token
    return client.post(E5_PATH, headers=headers)


def deny_reason(response: httpx.Response) -> str:
    """The deny reason: JSON body 'reason', or the 'reason:' prefix of the one-line text body (git routes)."""
    try:
        return str(response.json()["reason"])
    except (ValueError, KeyError, TypeError):
        return response.text.split(":", 1)[0].strip()


def forged_token(audience: str, *, expired: bool = False) -> str:
    """A JWT signed by a throwaway EC P-256 key the stand does not know; iss comes from the stand variables."""
    key = ec.generate_private_key(ec.SECP256R1())
    now = int(time.time())
    claims = {
        "iss": env("TOKEN_ISSUER"),
        "aud": audience,
        "sub": "stand-forged",
        "jti": uuid.uuid4().hex,
        "iat": now - 7200 if expired else now,
        "exp": now - 3600 if expired else now + 600,
    }
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "stand-forged"})


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def fingerprint(value: str) -> str:
    """SHA-256 of a header value: the only form a credential may take in an assertion message."""
    return hashlib.sha256(value.encode()).hexdigest()


def scheme(value: str) -> str:
    """The auth scheme of an `Authorization` value (`Basic`, `Bearer`), never the credential after it."""
    return value.split(" ", 1)[0] if value else ""


def p99(samples: list[float]) -> float:
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, math.ceil(0.99 * len(ordered)) - 1)]


def timed(call: Callable[[], httpx.Response]) -> tuple[httpx.Response, float]:
    """One call and its round trip in milliseconds."""
    started = time.perf_counter()
    response = call()
    return response, (time.perf_counter() - started) * 1000


def git_env(token: str) -> dict[str, str]:
    """Environment for a `git` run sending the caller token as a bearer header: the token never appears in argv."""
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Bearer {token}",
        **({"GIT_SSL_CAINFO": env("CA_PATH")} if env("CA_PATH") else {}),
    }


def refresh_mode(log_text: str) -> str | None:
    """The TMS refresh mode of the last listener start in a backend log, or None when the line is absent."""
    found = _REFRESH_MODE.findall(log_text)
    return found[-1] if found else None


def pod_refresh_mode(pod: str) -> str | None:
    """The refresh mode one backend pod logged at listener start, read with `kubectl logs` (KUBE_NAMESPACE optional)."""
    namespace = ["--namespace", env("KUBE_NAMESPACE")] if env("KUBE_NAMESPACE") else []
    result = subprocess.run(  # noqa: S603 - fixed kubectl argv; the pod name comes from the stand variables
        ["kubectl", "logs", pod, *namespace],  # noqa: S607 - kubectl is resolved from the operator's PATH
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"kubectl logs {pod} exited {result.returncode}"
    return refresh_mode(result.stdout)
