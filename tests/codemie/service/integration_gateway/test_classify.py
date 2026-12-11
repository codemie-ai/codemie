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

from __future__ import annotations

import json

import pytest

from codemie.rest_api.models.settings import CredentialValues, Settings, SettingType
from codemie.service.integration_credentials.resolver import IntegrationResolver, ResolvedIntegration
from codemie.service.integration_gateway.callers import AllowedIntegration
from codemie.service.integration_gateway.candidates import candidates_of, match
from codemie.service.integration_gateway.catalogue import Catalogue, Override, Rule, load_catalogue
from codemie.service.integration_gateway.classify import RawFacts, classify, raw_final_escaped
from codemie.service.integration_gateway.contract.loader import contract_path, validator
from codemie.service.integration_gateway.protocol import ProtocolRequest
from codemie.service.integration_gateway.protocol_http import HTTP
from codemie.service.integration_gateway.protocol_registry import PROTOCOLS
from codemie.service.integration_gateway.types import Deny, E5Request
from codemie.service.integration_gateway.urls import normalize_path
from codemie.service.integration_gateway.validate import select_path, type_checks, validate
from tests.codemie.service.integration_gateway.integrations import address, gitlab, jira

VECTORS = json.loads(contract_path("vectors/c73.json").read_text())
HARDENING = json.loads(contract_path("vectors/hardening.json").read_text())
CATALOGUE = load_catalogue()
_BY_TYPE = {
    "gitlab": lambda: gitlab("s1", "https://h.example"),
    "jira": lambda: jira("s1", "https://jira.example"),
    "jira-cloud": lambda: jira("s1", "https://acme.atlassian.example", cloud=True),
}


def _setting(spec: dict) -> Settings:
    row = Settings(
        id="s1",
        user_id="u1",
        project_name="p1",
        setting_type=SettingType.USER,
        credential_type=spec["credential_type"],
        credential_values=[],
    )
    row.credential_values = [
        CredentialValues.model_construct(key="url", value=spec["url"]),
        CredentialValues.model_construct(key="token", value="stored"),
    ]
    return row


def _integration(case: dict) -> AllowedIntegration | None:
    """The allowed integration a vector names: by integration type, or its stored setting through the resolver."""
    if "setting" in case:
        resolved = IntegrationResolver().resolve_row("s1", _setting(case["setting"]))
        return AllowedIntegration("s1", resolved.api) if isinstance(resolved, ResolvedIntegration) else None
    return _BY_TYPE[case["integration_type"]]()


def _rule_outcome(case: dict) -> str:
    """An inline-rule vector: the rule's path entry, the type checks and its handler with the rule's overrides."""
    rule = Rule.from_json(case["rule"])
    catalogue = Catalogue((), (rule,))
    path = normalize_path("/" + case["rest"])
    if isinstance(path, Deny):
        return path.reason.value
    rest = path.removeprefix("/")
    entry = catalogue.path_entry(rule.integration_type, rest)
    if entry is None:
        return "bad_path"
    refused = type_checks(_e5(case), catalogue)
    if refused is not None:
        return refused.reason.value
    return classify(
        case["method"],
        rest,
        entry.path_class,
        rule.classification_overrides,
        RawFacts(raw_had_escape=raw_final_escaped(case["rest"]), body_complete=case.get("body_complete", True)),
    )


def _e5(case: dict, raw_path: str = "") -> E5Request:
    """The vector as an `/i/` request: its method, header names, raw query and body state."""
    return E5Request(
        header_names=tuple(case.get("header_names", ())),
        body_prefix=b"",
        body_complete=case.get("body_complete", True),
        caller_token="caller",
        route_id="i",
        method=case["method"],
        raw_path=raw_path,
        raw_query=case.get("raw_query"),
    )


def _outcome(case: dict) -> str:
    """What the `/i/` flow makes of the vector: no_integration, bad_path, or the classification the gate reads.

    It runs the gateway's own steps: validation, the candidate match, `select_path` (route, classify, hardening) and
    the matched handler.
    """
    if "rule" in case:
        return _rule_outcome(case)
    integration = _integration(case)
    if integration is None:
        return "no_integration"
    request = _e5(case, f"/i/{address(integration)}/{case['rest']}")
    validated = validate(request, CATALOGUE)
    if isinstance(validated, Deny):
        return validated.reason.value
    matched = match(candidates_of(integration), validated.remainder)
    if isinstance(matched, Deny):
        return matched.reason.value
    selected = select_path(request, validated, *matched, CATALOGUE)
    if isinstance(selected, Deny):
        return selected.reason.value
    proto = ProtocolRequest.of(request, selected, ())
    return PROTOCOLS.handler_for(selected.path_class).classify(proto)


def test_c73_vectors_match_schema():
    validator("vectors.schema.json#/$defs/c73").validate(VECTORS)


def test_c73_vectors_are_keyed_by_integration_type_not_route():
    assert all("route_id" not in case and "route" not in case for case in VECTORS["cases"])


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_c73_vector(case):
    assert _outcome(case) == case["expected"]


def test_hardening_vectors_match_the_c73_schema():
    validator("vectors.schema.json#/$defs/c73").validate(HARDENING)


@pytest.mark.parametrize("case", HARDENING["cases"], ids=lambda c: c["name"])
def test_hardening_vector(case):
    """AC6: the raw-HTTP hardening the gateway keeps on top of the core's classification."""
    assert _outcome(case) == case["expected"]


def test_c73_and_hardening_vectors_do_not_overlap():
    assert not {c["name"] for c in VECTORS["cases"]} & {c["name"] for c in HARDENING["cases"]}


def test_classify_takes_remainder_and_path_class():
    assert classify("POST", "g/r.git/git-upload-pack", "git") == "read"
    assert classify("POST", "g/sub/r.git/git-receive-pack", "git") == "push"
    assert classify("POST", "g/r.git/git-upload-pack", "git", raw=RawFacts(raw_had_escape=True)) == "write"


def test_pack_segment_on_an_api_path_is_a_write():
    assert classify("POST", "api/v4/projects/1/repository/files/git-upload-pack", "api") == "write"
    assert classify("POST", "api/v4/projects/1/repository/files/git-receive-pack", "api") == "write"
    assert HTTP.classify(ProtocolRequest(method="POST", remainder="g/r.git/git-upload-pack")) == "write"


def test_overrides_are_read_from_the_given_tuple():
    overrides = (Override("POST", "api/graphql", "read"),)
    assert classify("POST", "api/graphql", "api", overrides) == "read"
    assert classify("POST", "api/graphql", "api") == "write"
    assert classify("POST", "api/graphql", "api", overrides, RawFacts(body_complete=False)) == "write"


def test_lower_case_method_is_not_a_read():
    assert classify("get", "projects", "api") == "write"


def test_partial_body_turns_only_an_override_read_into_a_write():
    assert classify("GET", "g/r.git/info/refs", "git", raw=RawFacts(body_complete=False)) == "read"
    assert classify("POST", "g/r.git/git-upload-pack", "git", raw=RawFacts(body_complete=False)) == "read"


def test_gateway_read_set_is_the_platform_safe_method_set():
    from codemie_tools.base.codemie_tool import CodeMieTool

    from codemie.service.integration_gateway import classify as classify_module
    from codemie.service.integration_gateway import validate as validate_module

    assert classify_module._READ_METHODS is CodeMieTool._SAFE_HTTP_METHODS
    assert validate_module._READ_METHODS is CodeMieTool._SAFE_HTTP_METHODS


def test_git_class_takes_its_smart_http_verdict_from_the_shared_rule(monkeypatch):
    from codemie.service import git_http
    from codemie.service.integration_gateway import classify as classify_module

    assert classify_module.smart_http_operation is git_http.smart_http_operation
    calls = []

    def shared(method, path):
        calls.append((method, path))
        return "write"

    monkeypatch.setattr(classify_module, "smart_http_operation", shared)
    assert classify("POST", "g/r.git/anything", "git") == "push"
    assert calls == [("POST", "g/r.git/anything")]


def test_receive_pack_advertisement_stays_a_read():
    """`GET info/refs?service=git-receive-pack`: the remainder carries no query, and the advertisement is a read."""
    assert classify("GET", "g/r.git/info/refs", "git") == "read"
