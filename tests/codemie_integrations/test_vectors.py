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

"""The core vectors (``tests/codemie_integrations/vectors/*.json``), one test per case: no network, no DB.

Every Api is built through the registry (``api_for``), as the adapters build it. A vector file is::

    {
      "config_class": "GitlabConfig",          # a class exported by codemie_integrations.config
      "configs": {"pat": {...fields...}},       # named configs the cases share
      "cases": [{
        "name": "...",                          # unique in the file; the test id is "<file>: <name>"
        "config": "pat" | {...fields...},       # a named config or inline fields
        "api_options": {...},                   # optional: keyword arguments the Api class takes beyond the config
        "check": "upstream" | "route" | "classify" | "credential_needs" | "credential_kinds" | "credential",
        "input": {...},                         # per check, below
        "expected": ...,                        # per check, below
        "tokens": {"<provider>|<integration id>|<user id>": "<token>"},  # credential: the fake TokenSource; a
                                                # missing key is ConsentRequired
        "token_calls": [{"provider", "integration_id", "user_id"}]       # credential: the TokenSource calls made
      }]
    }

Checks:
- ``upstream``: no input; expected ``{"primary": "<origin url>", "base_path": "...", "extras": {"<name>":
  {"origin": "<origin url>", "base_path": "..."}}}``.
- ``route``: input ``{"origin": "<scheme://host[:port]>", "path": "/..."}``; expected ``"api"``, ``"git"`` or null.
- ``classify``: input ``{"method", "path", "query"?}`` as the ``ApiRequest``; expected the operation kind.
- ``credential_needs``: no input; expected the ``CredentialNeeds`` fields (``headers`` as a list).
- ``credential_kinds``: no input; expected the kinds as a list.
- ``credential``: input the ``CredentialFacts`` fields; expected ``{"kind": "plan", "bearer": "<token>"}``,
  ``{"kind": "plan", "basic": {"username", "password"}}``, ``{"kind": "plan", "headers": {...}}``,
  ``{"kind": "consent_required", "provider", "integration_id"}`` or ``{"kind": "refusal", "reason"}``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from codemie_integrations import config as config_models
from codemie_integrations.api import IntegrationApi
from codemie_integrations.registry import api_for
from codemie_integrations.values import (
    ApiRequest,
    ConsentRequired,
    CredentialFacts,
    CredentialPlan,
    Origin,
    Refusal,
    parse_base_url,
)


def _vector_files() -> list[Any]:
    return sorted(
        (Path(__file__).parent / "vectors").iterdir(),
        key=lambda entry: entry.name,
    )


def _cases() -> list[Any]:
    params = []
    for entry in _vector_files():
        if not entry.name.endswith(".json"):
            continue
        document = json.loads(entry.read_text(encoding="utf-8"))
        stem = entry.name.removesuffix(".json")
        names = [case["name"] for case in document["cases"]]
        assert len(names) == len(set(names)), f"duplicate case names in {entry.name}"
        params.extend(pytest.param(document, case, id=f"{stem}: {case['name']}") for case in document["cases"])
    return params


class _FakeTokenSource:
    def __init__(self, tokens: dict[str, str]) -> None:
        self._tokens = tokens
        self.calls: list[dict[str, str]] = []

    def access_token(self, *, provider: str, integration_id: str, user_id: str) -> str | ConsentRequired:
        self.calls.append({"provider": provider, "integration_id": integration_id, "user_id": user_id})
        token = self._tokens.get(f"{provider}|{integration_id}|{user_id}")
        return token if token is not None else ConsentRequired(provider, integration_id, "no consent in the vector")


def _api(document: dict[str, Any], case: dict[str, Any]) -> IntegrationApi:
    fields = case["config"]
    if isinstance(fields, str):
        fields = document["configs"][fields]
    config = getattr(config_models, document["config_class"])(**fields)
    api = api_for(config)
    assert isinstance(api, IntegrationApi), api
    options = case.get("api_options")
    return type(api)(config, **options) if options else api


def _origin(url: str) -> Origin:
    parsed = parse_base_url(url)
    assert not isinstance(parsed, Refusal), parsed
    return parsed[0]


def _plan_expectation(expected: dict[str, Any]) -> CredentialPlan:
    if "bearer" in expected:
        return CredentialPlan.bearer(expected["bearer"])
    if "basic" in expected:
        return CredentialPlan.basic(expected["basic"]["username"], expected["basic"]["password"])
    return CredentialPlan(headers=expected["headers"])


def _check_credential(api: IntegrationApi, case: dict[str, Any]) -> None:
    tokens = _FakeTokenSource(case.get("tokens", {}))
    result = api.credential(CredentialFacts(**case.get("input", {})), tokens)
    expected = case["expected"]
    kind = expected["kind"]
    if kind == "plan":
        assert isinstance(result, CredentialPlan), result
        assert result == _plan_expectation(expected)
        assert result.kinds() == api.credential_kinds()
    elif kind == "consent_required":
        assert isinstance(result, ConsentRequired), result
        assert (result.provider, result.integration_id) == (expected["provider"], expected["integration_id"])
    else:
        assert result == Refusal(expected["reason"])
    assert tokens.calls == case["token_calls"]


@pytest.mark.parametrize(("document", "case"), _cases())
def test_vector(document: dict[str, Any], case: dict[str, Any]) -> None:
    api = _api(document, case)
    check = case["check"]
    given = case.get("input", {})
    expected = case.get("expected")

    if check == "upstream":
        upstream = api.upstream()
        assert expected == {
            "primary": upstream.primary.url(),
            "base_path": upstream.base_path,
            "extras": {e.name: {"origin": e.origin.url(), "base_path": e.base_path} for e in upstream.extras},
        }
    elif check == "route":
        assert api.route(_origin(given["origin"]), given["path"]) == expected
    elif check == "classify":
        assert api.classify(ApiRequest(**given)).kind == expected
    elif check == "credential_needs":
        needs = api.credential_needs()
        assert expected == {
            "method": needs.method,
            "path": needs.path,
            "headers": sorted(needs.headers),
            "payload_hash": needs.payload_hash,
        }
    elif check == "credential_kinds":
        assert api.credential_kinds() == frozenset(expected)
    elif check == "credential":
        _check_credential(api, case)
    else:
        pytest.fail(f"unknown check {check!r}")
