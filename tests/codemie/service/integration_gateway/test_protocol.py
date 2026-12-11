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


"""Protocol handlers: the interface, its input, the registry, and the HTTP and git smart-HTTP handlers."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from codemie.service.integration_gateway.approvals import BodyBinding, GitPushBinding, PartialBodyBinding
from codemie.service.integration_gateway.classify import classify
from codemie.core.tool_confirmation_policy import ToolCallPolicy
from codemie.service.integration_gateway.callers import CallerKinds
from codemie.service.integration_gateway.catalogue import (
    Catalogue,
    CatalogueError,
    Override,
    load_catalogue,
)
from codemie.service.integration_gateway.contract.loader import contract_path
from codemie.service.integration_gateway.decide import Decider
from codemie.service.integration_gateway.protocol import (
    READ_METHODS,
    HandlerDefaults,
    ProtocolRegistry,
    ProtocolRequest,
    RawFacts,
    generic_preview,
)
from codemie.service.integration_gateway.protocol_git import GIT_SMART_HTTP
from codemie.service.integration_gateway.protocol_http import HTTP
from codemie.service.integration_gateway.protocol_registry import PROTOCOLS
from codemie.service.integration_gateway.types import Allow, Deny, DenyReason
from tests.codemie.service.integration_gateway.test_decide import (
    BODY,
    CATALOGUE,
    KIND,
    NOW,
    Setup,
    _request,
    _write,
    logs,  # noqa: F401 - the decide log capture fixture
)


def _selected(rest: str = "api/v4/projects/1/issues", url: str = "https://h.example/api/v4/projects/1/issues"):
    return SimpleNamespace(
        rest=rest, normalized_url=url, integration=SimpleNamespace(setting_id="setting-0"), operation=None
    )


def test_registry_returns_none_for_an_unknown_class_and_a_read_only_view():
    handler = object()
    registry = ProtocolRegistry({"x": handler})
    assert registry.handler_for("x") is handler
    assert registry.handler_for("y") is None
    assert registry.handler_for(None) is None
    with pytest.raises(TypeError):
        registry.handlers["y"] = handler


def test_protocol_request_of_takes_the_raw_facts_from_the_request():
    request = _request(
        method="POST",
        raw_path="/i/setting-0/api/v4/projects/1/%69ssues",
        body_prefix=BODY,
        body_complete=False,
        content_type="a/b",
    )
    proto = ProtocolRequest.of(request, _selected(), ())
    assert proto.method == "POST"
    assert proto.remainder == "api/v4/projects/1/issues"
    assert proto.normalized_url == "https://h.example/api/v4/projects/1/issues"
    assert proto.integration == "setting-0"
    assert proto.overrides == ()
    assert proto.raw.raw_had_escape is True
    assert proto.raw.body_complete is False
    assert proto.content_type == "a/b"
    assert proto.body_prefix == request.body_prefix
    assert ProtocolRequest.of(_write(), _selected(), ()).raw == RawFacts()


def _http_write(**overrides) -> ProtocolRequest:
    fields = {
        "method": "POST",
        "remainder": "api/graphql",
        "normalized_url": "https://h.example/api/graphql",
        "integration": "setting-0",
        "content_type": "application/json",
        "body_prefix": BODY,
    }
    fields.update(overrides)
    return ProtocolRequest(**fields)


def test_http_handler_reads_by_method_or_complete_override_and_binds_partial_bodies():
    graphql_read = (Override("POST", "api/graphql", "read"),)
    partial = RawFacts(body_complete=False)

    assert HTTP.classify(_http_write(method="GET")) == "read"
    assert HTTP.classify(_http_write(overrides=graphql_read)) == "read"
    assert HTTP.classify(_http_write(overrides=graphql_read, raw=partial)) == "write"
    assert HTTP.classify(_http_write()) == "write"

    url = "https://h.example/api/graphql"
    assert HTTP.binding(_http_write(raw=partial), "write") == PartialBodyBinding("setting-0", "POST", url)
    assert HTTP.binding(_http_write(), "write") == BodyBinding(
        "setting-0", "POST", url, hashlib.sha256(BODY).hexdigest()
    )
    assert HTTP.binding(_http_write(raw=partial), "read") == PartialBodyBinding("setting-0", "POST", url, "read")
    assert HTTP.binding(_http_write(), "read") == BodyBinding(
        "setting-0", "POST", url, hashlib.sha256(BODY).hexdigest(), "read"
    )
    request = _http_write()
    assert HTTP.preview(request, None) == generic_preview(request)
    shown = generic_preview(request)
    assert (shown["body"], shown["body_bytes"]) == (BODY.decode(), len(BODY))
    token = b'{"t": "glpat-' + b"x" * 20 + b'"}'
    assert generic_preview(_http_write(body_prefix=token))["body"] == '{"t": "***"}'


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param("https://u:p@h/x?a=1&service=s", "https://h/x?a=***&service=***", id="userinfo_and_values_masked"),
        pytest.param("https://h/repos/org/sk-learn/pulls", "https://h/repos/org/sk-learn/pulls", id="path_untouched"),
        pytest.param("https://h/refs/heads/sk-123", "https://h/refs/heads/sk-123", id="ref_path_untouched"),
    ],
)
def test_generic_preview_url_is_the_masked_card_form(url, expected):
    request = _http_write(normalized_url=url)

    assert generic_preview(request)["url"] == expected
    assert generic_preview(request, body="binary")["url"] == expected
    assert generic_preview(request, body="size")["url"] == expected


def test_unselected_request_previews_method_url_type_and_size_only():
    request = _request(method="POST", raw_path="/i/x/y", content_type="application/json", body_prefix=b'{"a": 1}')
    url = "https://u:p@h.example/y?k=v"

    proto = ProtocolRequest.unselected(request, url)

    assert (proto.remainder, proto.integration, proto.overrides, proto.normalized_url) == ("", "", (), url)
    assert proto.raw == RawFacts(raw_had_escape=False, body_complete=True)
    assert generic_preview(proto, body="size") == {
        "method": "POST",
        "url": "https://h.example/y?k=***",
        "headers": {"content-type": "application/json"},
        "body_bytes": 8,
    }


PUSH_URL = "https://h.example/g/r.git/git-receive-pack"
NEW = "1" * 40


def _push_body() -> bytes:
    payload = f"{'0' * 40} {NEW} refs/heads/main\n".encode()
    return b"%04x" % (len(payload) + 4) + payload + b"0000PACK"


def test_default_registry_maps_api_and_git_and_the_push_binding_is_lazy():
    assert PROTOCOLS.handler_for("api") is HTTP
    assert PROTOCOLS.handler_for("git") is GIT_SMART_HTTP
    assert PROTOCOLS.handler_for("other") is None
    assert PROTOCOLS.handler_for(None) is None

    push = ProtocolRequest(
        "POST", "g/r.git/git-receive-pack", PUSH_URL, "setting-0", content_type="a/b", body_prefix=_push_body()
    )
    assert GIT_SMART_HTTP.classify(push) == "push"
    bind = GIT_SMART_HTTP.binding(push, "push")
    assert callable(bind)
    assert bind() == GitPushBinding("setting-0", "g/r.git", {"refs/heads/main": NEW})
    assert GIT_SMART_HTTP.preview(push, "push") == {
        "method": "POST",
        "url": PUSH_URL,
        "headers": {"content-type": "a/b"},
        "body_binary": True,
        "body_bytes": len(_push_body()),
    }
    assert GIT_SMART_HTTP.audit_query_values == frozenset({"service"})
    assert HTTP.audit_query_values == frozenset()
    with pytest.raises(KeyError):
        classify("POST", "x", None)


def test_load_refuses_a_path_class_without_a_handler(tmp_path):
    document = json.loads(contract_path("catalogue.json").read_text())
    document["rules"] = [
        {
            "integration_type": "x",
            "kind": "credential",
            "credential_class": "X",
            "paths": [{"glob": "**", "class": "other"}],
        }
    ]
    path = tmp_path / "catalogue.json"
    path.write_text(json.dumps(document))

    with pytest.raises(CatalogueError, match=r"catalogue path classes with no handler: \['other'\]"):
        load_catalogue(path, path_classes=PROTOCOLS.handlers)
    assert load_catalogue(path) is not None
    assert load_catalogue(path_classes=PROTOCOLS.handlers) is not None


def test_every_packaged_path_class_has_a_handler():
    from codemie.service.integration_gateway.public_hosts import PUBLIC_HOST_PATH_CLASS

    catalogue = load_catalogue()
    classes = {entry.path_class for rule in catalogue.rules for entry in rule.paths} | {PUBLIC_HOST_PATH_CLASS}
    assert all(PROTOCOLS.handler_for(path_class) is not None for path_class in classes)


def test_audit_url_keeps_only_the_named_query_values():
    from codemie.service.integration_gateway.urls import audit_url

    url = "https://h.example/g/r.git/info/refs?service=git-upload-pack&private_token=t&flag"
    assert (
        audit_url(url, frozenset({"service"}))
        == "https://h.example/g/r.git/info/refs?service=git-upload-pack&private_token=***&***"
    )
    assert audit_url(url, frozenset()) == "https://h.example/g/r.git/info/refs?service=***&private_token=***&***"
    assert audit_url("https://h.example/x", frozenset({"service"})) == "https://h.example/x"


def _rebuilt(s: Setup, protocols: ProtocolRegistry, catalogue: Catalogue = CATALOGUE) -> Setup:
    """The Setup's fakes behind a Decider given `protocols`."""
    kinds = CallerKinds()
    kinds.register(KIND, s.kind)
    s.decider = Decider(
        catalogue=catalogue,
        verifier=s.verifier,
        kinds=kinds,
        releaser=s.releaser,
        audit=s.audit,
        max_in_flight=4,
        clock=lambda: NOW,
        protocols=protocols,
    )
    return s


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        {"policy": ToolCallPolicy.AUTO_APPROVE},
        {"policy": ToolCallPolicy.APPROVE_FOR_ME},
        {"policy": ToolCallPolicy.ASK_FOR_APPROVAL},
        {"setup": True},
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_no_handler_denies_internal_before_gate(context, method, logs):  # noqa: F811
    s = _rebuilt(Setup(sink_state="pending", **context), ProtocolRegistry({}))
    result, _ = await s.decider.decide(_request(method=method, body_prefix=BODY if method == "POST" else b""))
    await s.decider.aclose()
    assert isinstance(result, Deny)
    assert result.reason is DenyReason.INTERNAL
    assert "find_or_create" not in s.rec.events
    assert s.releaser.calls == []
    [line] = [r.getMessage() for r in logs.records if "integration gateway decision " in r.getMessage()]
    assert "error=no_protocol_handler" in line


STUB_BINDING_MARK = "stub-binding"


class StubHandler(HandlerDefaults):
    audit_query_values = frozenset({"search"})

    def __init__(self) -> None:
        self.bound: list[object] = []

    def classify(self, request):
        return "read" if request.method in READ_METHODS else "write"

    def binding(self, request, classification):
        bound = BodyBinding(request.integration, request.method, request.normalized_url, STUB_BINDING_MARK)
        self.bound.append(bound)
        return bound

    def preview(self, request, classification):
        return {"stub": classification, "method": request.method}


@pytest.mark.asyncio
async def test_stub_handler_plugs_in_through_the_decider():
    # The path class is the core Api's route (`api`): the stub is the handler registered for it.
    catalogue = CATALOGUE
    stub = StubHandler()
    protocols = ProtocolRegistry({"api": stub})

    s = _rebuilt(Setup(catalogue=catalogue), protocols, catalogue)
    result, _ = await s.decider.decide(_request(raw_query="search=findme&private_token=t"))
    await s.decider.aclose()
    assert isinstance(result, Allow)
    urls = [row.url for records, _, _ in s.audit.calls for row in records]
    assert urls
    assert all(url.endswith("/projects?search=findme&private_token=***") for url in urls)

    s = _rebuilt(
        Setup(catalogue=catalogue, policy=ToolCallPolicy.APPROVE_FOR_ME, sink_state="pending"), protocols, catalogue
    )
    result, _ = await s.decider.decide(_write())
    await s.decider.aclose()
    assert isinstance(result, Deny)
    assert result.reason is DenyReason.APPROVAL_REQUIRED
    assert s.sink.display.request == {"stub": "write", "method": "POST"}
    assert s.sink.binding.body_sha256 == STUB_BINDING_MARK
    assert s.sink.binding is stub.bound[-1]


_UPLOAD_URL = "https://h.example/g/r.git/git-upload-pack"


@pytest.mark.parametrize(
    ("handler", "request_", "expected"),
    [
        pytest.param(HTTP, _http_write(method="GET"), True, id="http_get"),
        pytest.param(HTTP, _http_write(), False, id="http_plain_post"),
        pytest.param(
            HTTP, _http_write(overrides=(Override("POST", "api/graphql", "read"),)), True, id="http_override_read_post"
        ),
        pytest.param(
            HTTP,
            _http_write(overrides=(Override("POST", "api/graphql", "read"),), raw=RawFacts(body_complete=False)),
            False,
            id="http_override_read_partial_body",
        ),
        pytest.param(
            GIT_SMART_HTTP,
            ProtocolRequest("POST", "g/r.git/git-upload-pack", _UPLOAD_URL, "setting-0", body_prefix=b"0000"),
            True,
            id="git_upload_pack",
        ),
        pytest.param(
            GIT_SMART_HTTP,
            ProtocolRequest(
                "POST",
                "g/r.git/git-upload-pack",
                _UPLOAD_URL,
                "setting-0",
                raw=RawFacts(body_complete=False),
                body_prefix=b"0000",
            ),
            True,
            id="git_upload_pack_partial_body",
        ),
        pytest.param(
            GIT_SMART_HTTP,
            ProtocolRequest("POST", "g/r.git/git-receive-pack", PUSH_URL, "setting-0", body_prefix=_push_body()),
            False,
            id="git_push",
        ),
        pytest.param(
            GIT_SMART_HTTP,
            ProtocolRequest("POST", "g/r.git/other", "https://h.example/g/r.git/other", "setting-0"),
            False,
            id="git_plain_post",
        ),
    ],
)
def test_handler_is_safe_is_classify_read(handler, request_, expected):
    assert handler.is_safe(request_) is expected
    assert handler.is_safe(request_) is (handler.classify(request_) == "read")


@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "POST", "DELETE"])
def test_gateway_read_methods_match_the_tool_safe_answer(method):
    from codemie_tools.base.codemie_tool import CodeMieTool

    assert (method in READ_METHODS) is CodeMieTool._http_method_is_safe({"method": method})


def test_a_post_search_is_unsafe_on_both_sides():
    from codemie_tools.base.codemie_tool import CodeMieTool

    assert CodeMieTool._http_method_is_safe({"method": "POST"}) is False
    assert HTTP.is_safe(_http_write(remainder="rest/api/2/search")) is False


def test_no_shipped_override_makes_a_jira_post_search_a_read():
    catalogue = json.loads(contract_path("catalogue.json").read_text())
    for rule in catalogue["rules"]:
        if not rule["integration_type"].startswith("jira"):
            continue
        for override in rule.get("classification_overrides", []):
            assert not (override["method"] == "POST" and "search" in override["path_pattern"]), override
