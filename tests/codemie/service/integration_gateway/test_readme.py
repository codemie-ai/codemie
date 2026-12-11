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

"""The repo-root pointer README lists exactly the headers the gateway must strip and the DevOps preconditions."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from codemie.service.integration_gateway.adapters.agentgateway.mapping import (
    CALLER_TOKEN_HEADER,
    PATH_HEADER,
    TLS_HEADER,
    UPSTREAM_HEADER,
)
from codemie.service.integration_gateway.catalogue import load_catalogue
from codemie.service.integration_gateway.validate import type_checks

_README = Path(__file__).resolve().parents[4] / "integration-gateway" / "contract" / "README.md"
_HEADING = "## Strip list"
_UPSTREAM_HEADING = "## Upstream strip list"
_ROUTE_POLICY_HEADERS = ("PRIVATE-TOKEN", "JOB-TOKEN", "Cookie", "Proxy-Authorization")
_EXAMPLE_HEADING = "### DevOps example for `/i/`"


def _strip_list(text: str, heading: str = _HEADING) -> set[str]:
    lines = text.splitlines()
    start = lines.index(heading) + 1
    names: set[str] = set()
    for line in lines[start:]:
        if line.startswith("#"):
            break
        stripped = line.strip()
        if stripped.startswith("- `") and stripped.endswith("`"):
            names.add(stripped[3:-1].casefold())
    return names


def test_strip_list_names_only_the_gateway_headers_and_refers_to_the_contract_lists() -> None:
    """AC17: the method-override names have one owner, `catalogue.json`; the strip list holds none of them, and no
    per-type caller-credential list is referred to."""
    text = _README.read_text(encoding="utf-8")
    expected = {
        "cookie",
        "proxy-authorization",
        "private-token",
        "job-token",
        UPSTREAM_HEADER,
        TLS_HEADER,
        PATH_HEADER,
    }

    assert _strip_list(text) == expected
    section = text[text.index(_HEADING) :]
    for needle in ("catalogue.json", "method_overrides", "allowedRequestHeaders"):
        assert needle in section, needle
    assert "`caller_credentials`" not in section
    assert "caller_credentials.headers" not in text


def test_override_headers_are_stripped_from_the_upstream_leg_after_the_authz_call() -> None:
    """CR-002: defence in depth; the override headers reach the authz call and are then stripped upstream. The caller
    token header is stripped on that leg too."""
    text = _README.read_text(encoding="utf-8")
    expected = {name.casefold() for name in load_catalogue().method_overrides.headers} | {CALLER_TOKEN_HEADER}

    assert _strip_list(text, _UPSTREAM_HEADING) == expected
    section = " ".join(text[text.index(_UPSTREAM_HEADING) :].split())
    assert "after the authz call" in section
    assert "never before it" in section


def test_readme_lists_the_override_headers_for_allowed_request_headers() -> None:
    """AC17 / AR-1: every override header of the catalogue is listed for extAuth `allowedRequestHeaders`."""
    text = _README.read_text(encoding="utf-8")
    start = text.index("The method-override headers are in `allowedRequestHeaders`")
    precondition = text[start : text.index("\n4. ", start)]
    for name in load_catalogue().method_overrides.headers:
        assert name in precondition.casefold(), name


def test_readme_states_the_caller_authorization_is_never_forwarded_on_the_integration_route() -> None:
    flat = " ".join(_README.read_text(encoding="utf-8").split())

    assert "removes the caller's `Authorization`" in flat and "on `/i/`" in flat


def test_readme_states_the_preconditions_and_pin_recipe() -> None:
    text = _README.read_text(encoding="utf-8")

    for needle in ("allowedRequestHeaders", "content-type", "x-codemie-", "sha256sum", "git rev-parse HEAD"):
        assert needle in text
    assert "src/codemie/service/integration_gateway/contract/" in text


def test_readme_states_the_single_gateway_worker_precondition() -> None:
    text = _README.read_text(encoding="utf-8")

    assert "WORKERS=1" in text
    assert "INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT" in text


def test_readme_states_the_llm_listener_preconditions() -> None:
    text = _README.read_text(encoding="utf-8")

    assert "/v1/integration-gateway/llm/" in text
    assert "client certificate" in text
    assert "Authorization" in text and "unchanged" in text


def test_readme_states_the_integration_route_preconditions() -> None:
    """AC6 / C114: DevOps preconditions of the `/i/` route; the backend enforces none of them."""
    text = _README.read_text(encoding="utf-8")

    for needle in (
        "/i/",
        "NetworkPolicy",
        "backstop",
        "PreRouting",
        "a-int",
        "overwrite (set), not append",
        "link-local",
        "metadata",
        "client certificate",
        "GITLAB_IDENTIFIERS",
        "no_integration",
    ):
        assert needle in text, needle
    for header in (UPSTREAM_HEADER, TLS_HEADER, PATH_HEADER):
        assert f"`{header}`" in text


def _flat() -> str:
    return " ".join(_README.read_text(encoding="utf-8").split())


def test_readme_states_the_answer_kinds_and_the_host_address_format() -> None:
    flat = _flat()

    for kind in ("`allow`", "`allow+credential`", "`approval_required`", "`deny`"):
        assert kind in flat, kind
    assert "<gateway>/i/<host>[:port]/<path as in the real address>" in flat
    assert "longest prefix on a segment boundary" in flat
    assert "api.github.com/" in flat and "<ghe>/api/v3/" in flat
    assert "/i/<setting id>/" in flat and "no longer accepted" in flat
    route = flat[flat.index("## Integration route") :]
    assert "<setting id>/<rest>" not in route
    assert "`api/**`" not in route


def test_readme_states_the_mandatory_upstream_allowlist_its_owner_and_failure() -> None:
    flat = _flat()

    assert "The allowlist on `x-codemie-upstream` is mandatory" in flat
    assert "the hosts of the customer config's `public_host_groups`" in flat
    assert "FQDN egress policy" in flat
    assert "DevOps of the runtime repo adds a host before an integration on it is used" in flat
    assert "The backend does not link its settings to the allowlist" in flat
    assert "`allow`/`release` audit row" in flat and "used-up approval" in flat
    assert "optional DevOps hardening" not in flat


def test_readme_states_the_gateway_network_policy() -> None:
    flat = _flat()

    assert "NetworkPolicy on the gateway pods" in flat
    for needle in ("internal", "link-local", "metadata", "allows the backend", "host limits"):
        assert needle in flat.casefold(), needle


def test_readme_precondition_7_removes_the_caller_credentials_before_the_answer_headers() -> None:
    flat = _flat()

    for header in ("Authorization", "PRIVATE-TOKEN", "JOB-TOKEN", "Cookie", "Proxy-Authorization"):
        assert f"`{header}`" in flat, header
    assert "after `x-codemie-caller-token` is set, before the authz answer's headers are applied" in flat
    assert "only an `allow+credential` answer's `Authorization` reaches the upstream" in flat


def test_readme_states_the_deploy_precondition_and_the_approval_rule_kind() -> None:
    flat = _flat()

    assert "stop the sandbox sessions before deploying" in flat
    assert "no dual-format acceptance of `/i/<setting id>/`" in flat
    assert "reads are gated like writes under the session's write mode" not in flat


def test_readme_states_the_tool_call_policy_decides_asking_and_the_setup_phase_rules() -> None:
    flat = _flat()

    assert "The session's tool-call policy decides whether a request asks" in flat
    assert "a read under `ASK_FOR_APPROVAL` is `approval_required`" in flat
    assert "reads under `APPROVE_FOR_ME` and `AUTO_APPROVE` pass ungated" in flat
    assert "in the setup phase a write is `write_denied` and a read passes" in flat
    assert "a request waits for the user's approval" in flat


def test_readme_pin_recipe_re_pins_the_decision_model_files() -> None:
    flat = _flat()
    recipe = flat[flat.index("## Pin recipe") : flat.index("## Deployment preconditions")].casefold()

    assert "answer `kind`" in recipe
    assert (
        "re-pin `catalogue.json`, `e5.schema.json`, `e8.schema.json`, the vectors (`url.json` host addressing) "
        "and `index.json`"
    ) in recipe
    assert "vendored e4 schema" in recipe


def test_readme_pins_the_changed_contract_files() -> None:
    text = _README.read_text(encoding="utf-8")

    for name in ("schemas/v1/e8.schema.json", "schemas/v1/vectors.schema.json", "vectors/c73.json", "vectors/url.json"):
        assert name in text, name


def test_readme_pins_both_classification_vector_files() -> None:
    """AC6: the hardening cases have their own vector file, and the pin recipe names it next to `c73`."""
    text = _README.read_text(encoding="utf-8")
    recipe = " ".join(text[text.index("## Pin recipe") : text.index("## Deployment preconditions")].split())

    for name in ("vectors/c73.json", "vectors/hardening.json"):
        assert f"contract/{name} | sha256sum" in recipe, name
    assert "re-pin `vectors/c73.json` and `vectors/hardening.json`" in recipe.casefold()


def test_readme_pin_recipe_re_pins_the_github_provider_change() -> None:
    """CR-002: the GitHub provider change (S1-21) carries its own re-pin note in the Pin recipe."""
    text = _README.read_text(encoding="utf-8")
    recipe = " ".join(text[text.index("## Pin recipe") : text.index("## Deployment preconditions")].split())

    assert "2026-11-26" in recipe
    assert (
        "re-pin `catalogue.json`, `schemas/v1/vectors.schema.json`, `vectors/c73.json` and `vectors/url.json`" in recipe
    )


def test_readme_and_contract_name_no_sandbox_provider() -> None:
    from codemie.service.integration_gateway.contract.loader import ROOT

    texts = [_README.read_text(encoding="utf-8")]
    texts += [p.read_text(encoding="utf-8") for p in ROOT.rglob("*.json")]
    for text in texts:
        assert not any(word in text.lower() for word in ("atespace", "actor.ate.dev", "substrate"))


def test_readme_states_the_tool_call_id_is_forwarded_to_authz_only() -> None:
    flat = " ".join(_README.read_text(encoding="utf-8").split())

    assert "`X-Tool-Call-Id` is forwarded to authz only" in flat
    assert "`e5.schema.json` gained the optional `tool_call_id`, so re-pin it" in flat


def _section(start: str, end: str) -> str:
    """The README text from `start` up to the next `end`, whitespace collapsed."""
    flat = _flat()
    begin = flat.index(start)
    return flat[begin : flat.index(end, begin + len(start))]


def test_readme_states_the_integration_route_passes_responses_through_unchanged() -> None:
    assert (
        "The `/i/` route applies no response transformation: registry metadata, `dist.tarball` included, reaches npm "
        "byte for byte."
    ) in _section("## Integration route", "## Strip list")


def test_readme_states_there_is_no_catch_all_route_beside_the_integration_route() -> None:
    assert (
        "The gateway has no catch-all route besides `/i/`, so a request outside `/i/<public host>/` on the gateway "
        "host is refused, never routed elsewhere."
    ) in _section("## Integration route", "## Strip list")


def test_readme_states_the_registry_host_is_on_the_mandatory_allowlist() -> None:
    allowlist = _section("4. The allowlist on `x-codemie-upstream` is mandatory", " 5. ")

    assert "`registry.npmjs.org:443`" in allowlist
    assert "NetworkPolicy on the gateway pods" in _flat()


def test_readme_precondition_6_names_the_two_lanes() -> None:
    lanes = _section("6. One gateway worker per backend pod", " 7. The gateway's extAuth timeout")

    for needle in (
        "two lanes",
        "The integration lane (`INTEGRATION_GATEWAY_MAX_IN_FLIGHT`, default 8) refuses at once",
        "The fast lane",
        "on a public host",
        "`INTEGRATION_GATEWAY_FAST_MAX_IN_FLIGHT`, default 64",
        "waits briefly",
        "`INTEGRATION_GATEWAY_FAST_WAIT_MS`, default 200",
    ):
        assert needle in lanes, needle
    assert "are bounded without waiting" not in lanes


def test_readme_states_the_fast_lane_unavailable_causes() -> None:
    answers = _section("## Unavailable answers (503)", "## LLM listener")

    for needle in (
        "no slot of the fast lane frees within its wait",
        "a deny's included",
        "1000 rows",
        "every 50 ms or 100 rows",
        "full",
        "fails or hangs",
        "a fast-lane deny whose audit row is not committed answers `503`",
    ):
        assert needle in answers, needle
    assert "Every policy deny, including a push waiting for approval (`approval_required`), stays `403`" not in answers


def test_readme_states_npm_audit_is_unavailable_through_the_mirror() -> None:
    route = _section("## Integration route", "## Strip list")

    assert "`npm audit` is unavailable through the mirror" in route
    assert "GET and HEAD only" in route
    assert "a POST would also send the dependency tree outside" in route
    assert "the runtime sets `audit=false` in npmrc" in route


def test_readme_precondition_7_states_how_each_caller_credential_is_removed_and_the_order() -> None:
    seven = _section("7. The gateway removes the caller's `Authorization`", " 8. Deploy")

    assert "by `jwtAuthentication` with `preserveToken: false`, before extAuth" in seven
    assert "the authz answer then sets its own" in seven
    assert (
        "For `Authorization` the order is: after `x-codemie-caller-token` is set, before the authz answer's headers "
        "are applied"
    ) in seven
    assert "the caller token comes from the verified JWT" in seven
    assert "the caller's header is gone before the answer sets one" in seven
    assert "The route policy removes `PRIVATE-TOKEN`, `JOB-TOKEN`, `Cookie` and `Proxy-Authorization`" in seven
    assert "Never `remove` for `Authorization`: it would delete the integration's token" in seven
    # The order is claimed for `Authorization` alone: the answer never sets the other four.
    assert seven.count("before the authz answer's headers are applied") == 1
    assert seven.index("before the authz answer's headers are applied") < seven.index("The route policy removes")


def test_readme_strip_list_names_authorization_in_prose_with_its_mechanism() -> None:
    strip = _section("## Strip list", "## Upstream strip list")
    prose = strip[: strip.index("Strip: - ")]

    assert "`Authorization` on `/i/`" in prose
    assert "`jwtAuthentication`" in prose and "`preserveToken: false`" in prose and "before extAuth" in prose
    assert "authorization" not in _strip_list(_README.read_text(encoding="utf-8"))


def test_readme_deployment_precondition_4_agrees_with_the_strip_list() -> None:
    four = _section("4. The gateway strips", " 5. Credential headers")

    for name in (*_ROUTE_POLICY_HEADERS, UPSTREAM_HEADER, TLS_HEADER, PATH_HEADER):
        assert f"`{name}`" in four, name


def test_readme_and_docstring_no_longer_claim_every_allow_overwrites_authorization() -> None:
    flat = _flat()
    docstring = " ".join((type_checks.__doc__ or "").split())

    assert "There is no caller-credential list to strip" not in flat
    assert "overwritten by every allow" not in flat
    assert "every allow overwrites" not in docstring
    assert "overwrite" not in docstring
    assert "the gateway removes the caller's `Authorization`" in docstring


def _example() -> str:
    text = _README.read_text(encoding="utf-8")
    start = text.index(_EXAMPLE_HEADING)
    return text[start : text.index("\n## ", start)]


def _documents(text: str) -> list[dict[str, Any]]:
    blocks = re.findall(r"^```yaml\n(.*?)^```", text, flags=re.MULTILINE | re.DOTALL)
    return [doc for block in blocks for doc in yaml.safe_load_all(block) if doc]


def _of_kind(documents: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    (found,) = [doc for doc in documents if doc["kind"] == kind]
    return found


def _removed(node: Any) -> list[str]:
    """Every header name under any `remove` key of a parsed YAML node."""
    if isinstance(node, dict):
        own = [str(name).casefold() for name in node.get("remove") or []]
        return own + [name for value in node.values() for name in _removed(value)]
    if isinstance(node, list):
        return [name for value in node for name in _removed(value)]
    return []


def test_readme_example_runs_ext_auth_before_routing_with_the_caller_token_not_preserved() -> None:
    traffic = _of_kind(_documents(_example()), "AgentgatewayPolicy")["spec"]["traffic"]

    assert traffic["phase"] == "PreRouting"
    assert traffic["jwtAuthentication"]["preserveToken"] is False
    assert traffic["extAuth"]["failureMode"] == "FailClosed"


def test_readme_example_removes_the_headers_in_the_route_policy_and_never_authorization() -> None:
    route = _of_kind(_documents(_example()), "HTTPRoute")
    expected = {name.casefold() for name in (*_ROUTE_POLICY_HEADERS, CALLER_TOKEN_HEADER)}
    expected |= {name.casefold() for name in load_catalogue().method_overrides.headers}

    for rule in route["spec"]["rules"]:
        assert expected <= set(_removed(rule))
    assert "authorization" not in _removed(_documents(_README.read_text(encoding="utf-8")))


def test_readme_example_allows_listed_hosts_on_the_integration_route_alone() -> None:
    rules = _of_kind(_documents(_example()), "HTTPRoute")["spec"]["rules"]
    matches = [match for rule in rules for match in rule["matches"]]
    hosts = set()
    for match in matches:
        assert match["path"] == {"type": "PathPrefix", "value": "/i/"}
        headers = {header["name"]: header["value"] for header in match["headers"]}
        assert headers[TLS_HEADER] == "true"
        hosts.add(headers[UPSTREAM_HEADER])

    assert "registry.npmjs.org:443" in hosts


def test_readme_example_has_the_dynamic_backend_its_tls_note_and_the_network_policy() -> None:
    documents = _documents(_example())
    backend = _of_kind(documents, "AgentgatewayBackend")["spec"]
    network = _of_kind(documents, "NetworkPolicy")["spec"]
    excluded = [
        cidr for rule in network["egress"] for to in rule["to"] for cidr in to.get("ipBlock", {}).get("except", [])
    ]
    flat = " ".join(_example().split())

    assert backend["dynamicForwardProxy"] == {}
    assert backend["policies"]["tls"] == {}
    assert network["policyTypes"] == ["Egress"]
    assert "169.254.0.0/16" in excluded
    assert "one TLS profile per backend" in flat
    assert "public hosts need public CA roots" in flat
