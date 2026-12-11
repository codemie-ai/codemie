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

"""Cross-side agreement: every core ``classify`` vector gives the same operation kind through both adapters.

The adapters are a tool's ``is_safe`` (GitlabTool, GenericJiraIssueTool, GithubTool) and the gateway ``Decider``
(a stub releaser, a caller kind with the approve-for-me policy and a pending approval sink). Per vector:

- the core: ``api.classify`` returns the vector's expected kind (the vectors' own test covers it; asserted here so the
  three sides are compared to one stated truth);
- the tool: ``is_safe`` judges by the method alone (``http_method_is_safe`` of the upper-case method), so a POST the
  core reads (a search, a git fetch) still asks; what the tool runs without asking is a read for the core too. The
  request is built with the method in lower case (the tool upper-cases it) and an absolute URL on the setting's
  origin;
- the gateway: a ``read`` is allowed with no approval row; a ``write`` or ``push`` (a write for the gateway) is never
  allowed: it is denied ``approval_required`` or, for a git push whose command list cannot be bound,
  ``write_denied``, unless the gateway refuses the address before any decision (``bad_path`` for a path that does not
  normalize or that no route serves, ``no_integration`` for a path outside every base path). A path that changes
  under normalization (``//``, an escape) is hardened to a write, so it gets the same answer as the core's.
"""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

import pytest

from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.integration_gateway.types import Allow, Deny, DenyReason
from codemie_integrations import config as config_models
from codemie_integrations.registry import api_for
from codemie_integrations.rules.http_methods import http_method_is_safe
from codemie_integrations.values import ApiRequest, Refusal
from codemie_tools.core.project_management.jira.tools import GenericJiraIssueTool
from codemie_tools.core.vcs.github.tools import GithubTool
from codemie_tools.core.vcs.gitlab.tools import GitlabTool
from tests.codemie.service.integration_gateway.test_decide import BODY, Setup, _request
from codemie.service.integration_gateway.callers import AllowedIntegration

_TOOLS = {"gitlab": GitlabTool, "jira": GenericJiraIssueTool, "github": GithubTool}

# Every way the gateway refuses a write: the approval gate, an unbound push, or an address refused before any decision.
_WRITE_REFUSALS = frozenset(
    {DenyReason.APPROVAL_REQUIRED, DenyReason.WRITE_DENIED, DenyReason.BAD_PATH, DenyReason.NO_INTEGRATION}
)


def _vectors() -> list[Any]:
    params = []
    for entry in sorted(resources.files("codemie_integrations").joinpath("vectors").iterdir(), key=lambda e: e.name):
        if not entry.name.endswith(".json"):
            continue
        document = json.loads(entry.read_text(encoding="utf-8"))
        stem = entry.name.removesuffix(".json")
        for case in document["cases"]:
            if case["check"] == "classify":
                params.append(pytest.param(stem, document, case, id=f"{stem}: {case['name']}"))
    return params


def _config(document: dict[str, Any], case: dict[str, Any]):
    fields = case["config"]
    if isinstance(fields, str):
        fields = document["configs"][fields]
    return getattr(config_models, document["config_class"])(**fields)


def _serving_origin(api, path: str):
    """The origin of the Api that serves the path (GitHub's REST API is on its own origin); the primary otherwise."""
    return next((o for o in api.upstream().origins() if api.route(o, path) is not None), api.upstream().primary)


def _tool_args(stem: str, api, request: dict[str, Any]) -> dict[str, Any]:
    path = request["path"]
    query = request.get("query")
    url = f"{_serving_origin(api, path).url()}{path}" + (f"?{query}" if query else "")
    method = request["method"].lower()
    if stem == "jira":
        return {"method": method, "relative_url": url}
    return {"query": {"method": method, "url": url}}


@pytest.mark.parametrize(("stem", "document", "case"), _vectors())
def test_tool_is_safe_agrees_with_the_core(stem: str, document: dict[str, Any], case: dict[str, Any]) -> None:
    config = _config(document, case)
    api = api_for(config)
    assert not isinstance(api, Refusal)
    request = case["input"]
    kind = case["expected"]
    assert api.classify(ApiRequest(request["method"], request["path"], request.get("query"))).kind == kind

    tool = _TOOLS[stem](config=config)
    safe = tool.is_safe(_tool_args(stem, api, request))
    # the tool upper-cases the method; the core fails closed on a lower-case one, so it is asked of the upper-case one
    upper = ApiRequest(request["method"].upper(), request["path"], request.get("query", ""))
    assert safe is http_method_is_safe(upper.method)
    if safe:
        assert api.classify(upper).is_read


async def _gateway(api, request: dict[str, Any]):
    integration = AllowedIntegration("s1", api)
    origin = _serving_origin(api, request["path"])
    at = origin.url().split("://", 1)[1]  # host[:port], as the gateway's /i/<host[:port]>/<path>
    query = request.get("query")
    s = Setup(policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending")
    s.kind.default = (integration,)
    result, _ = await s.decider.decide(
        _request(
            route_id="i",
            method=request["method"],
            raw_path=f"/i/{at}{request['path']}",
            raw_query=query,
            body_prefix=BODY if request["method"] != "GET" else b"",
        )
    )
    return s, result


@pytest.mark.asyncio
@pytest.mark.parametrize(("stem", "document", "case"), _vectors())
async def test_gateway_decision_agrees_with_the_core(stem: str, document: dict[str, Any], case: dict[str, Any]) -> None:
    api = api_for(_config(document, case))
    assert not isinstance(api, Refusal)
    kind = case["expected"]
    s, result = await _gateway(api, case["input"])
    if kind == "read":
        assert isinstance(result, Allow), result
        assert "find_or_create" not in s.rec.events
    else:
        assert isinstance(result, Deny), result
        assert result.reason in _WRITE_REFUSALS, result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    ["/rest/api/2//search", "//rest/api/2/search", "/rest/api/2%2Fsearch", "/rest/api/2/sear%63h"],
    ids=["double slash", "double slash at the base path", "encoded slash", "escape"],
)
async def test_gateway_never_reads_a_search_post_whose_path_changes_under_normalization(path: str) -> None:
    """CR-005: the core classifies the normalized path; the raw path decides first that it cannot be a read."""
    api = api_for(config_models.JiraConfig(url="https://jira.example.com", token="pat-value"))
    _, result = await _gateway(api, {"method": "POST", "path": path})
    assert isinstance(result, Deny), result
    assert result.reason in _WRITE_REFUSALS, result
