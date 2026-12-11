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

from dataclasses import replace

import pytest

from codemie.service.integration_gateway.adapters.agentgateway.mapping import ADAPTER, to_e5, to_wire
from codemie.service.integration_gateway.catalogue import load_catalogue
from codemie.service.integration_gateway.contract.loader import validator
from codemie.service.integration_gateway.types import Deny, DenyReason, HttpAnswer, Upstream
from codemie.service.integration_gateway.validate import validate

BASE = [
    ("x-codemie-caller-token", "tok"),
    ("x-codemie-route", "i"),
    ("x-codemie-orig-path", "/i/gl-1/g/r.git/info/refs?service=git-upload-pack"),
    ("x-codemie-orig-method", "GET"),
    ("content-type", "application/json"),
    ("x-request-id", "rid-1"),
    ("traceparent", "00-abc-def-01"),
]


def test_absent_headers_map_to_none():
    req = to_e5([], b"")
    assert req.caller_token is None
    assert req.route_id is None
    assert req.method is None
    assert req.raw_path is None
    assert req.raw_query is None
    assert req.content_type is None
    assert req.request_id is None
    assert req.traceparent is None
    assert req.header_names == ()


def test_all_fields_mapped_and_query_split():
    req = to_e5(BASE, b"abc")
    assert req.caller_token == "tok"
    assert req.route_id == "i"
    assert req.method == "GET"
    assert req.raw_path == "/i/gl-1/g/r.git/info/refs"
    assert req.raw_query == "service=git-upload-pack"
    assert req.content_type == "application/json"
    assert req.request_id == "rid-1"
    assert req.traceparent == "00-abc-def-01"
    assert req.body_prefix == b"abc"


def test_path_without_query_has_no_raw_query():
    req = to_e5([("x-codemie-orig-path", "/p")], b"")
    assert (req.raw_path, req.raw_query) == ("/p", None)


def test_header_names_are_lowercased_deduped_without_values():
    req = to_e5([("X-Request-Id", "a"), ("x-request-id", "b"), ("Foo", "secret")], b"")
    assert req.header_names == ("x-request-id", "foo")


def test_names_compared_case_insensitively():
    req = to_e5([("X-CODEMIE-ROUTE", "i")], b"")
    assert req.route_id == "i"


@pytest.mark.parametrize(
    "name,field",
    [
        ("x-codemie-caller-token", "caller_token"),
        ("x-codemie-route", "route_id"),
        ("x-codemie-orig-path", "raw_path"),
        ("x-codemie-orig-method", "method"),
        ("content-type", "content_type"),
        ("x-request-id", "request_id"),
        ("traceparent", "traceparent"),
    ],
)
def test_duplicated_header_gives_none(name, field):
    req = to_e5([(name, "a"), (name.upper(), "b")], b"")
    assert getattr(req, field) is None


@pytest.mark.parametrize("sep", [", ", ","])
def test_joined_orig_path_passed_as_is_and_refused(sep):
    joined = sep.join(["/i/gl-1/g/r.git/git-receive-pack", "/i/gl-1/g/r.git/git-upload-pack"])
    req = to_e5(
        [
            ("x-codemie-caller-token", "tok"),
            ("x-codemie-route", "i"),
            ("x-codemie-orig-method", "POST"),
            ("x-codemie-orig-path", joined),
        ],
        b"",
    )
    assert req.raw_path == joined
    result = validate(req, load_catalogue())
    assert isinstance(result, Deny)
    assert result.reason == DenyReason.BAD_PATH


@pytest.mark.parametrize(
    "headers,expected",
    [
        ([("x-envoy-auth-partial-body", "false")], True),
        ([], False),
        ([("x-envoy-auth-partial-body", "true")], False),
        ([("x-envoy-auth-partial-body", "False")], False),
        ([("x-envoy-auth-partial-body", "false"), ("X-Envoy-Auth-Partial-Body", "false")], False),
        ([("x-envoy-auth-partial-body", "garbage")], False),
    ],
)
def test_body_complete(headers, expected):
    assert to_e5(headers, b"x").body_complete is expected


def test_e5_json_validates_against_schema():
    req = to_e5(BASE + [("x-envoy-auth-partial-body", "false")], b"abc")
    validator("e5.schema.json#/$defs/request").validate(req.to_json())


def test_to_wire_without_an_upstream_is_identity():
    answer = HttpAnswer(status=200, headers=(("a", "b"),), content_type="application/json", body=b"{}")
    assert to_wire(answer) is answer


def test_to_wire_keeps_an_unavailable_answer_503_with_retry_after_and_no_upstream():
    from codemie.service.integration_gateway.render import render

    wire = to_wire(render(Deny(DenyReason.UNAVAILABLE, "try again"), "/i/s/api/v4/x"))
    names = {n.lower() for n, _ in wire.headers}
    assert wire.status == 503
    assert "retry-after" in names
    assert "authorization" not in names
    assert not names & {"x-codemie-upstream", "x-codemie-tls", "x-codemie-path"}


@pytest.mark.parametrize("authorization", [None, "Bearer x"])
def test_both_allow_kinds_get_the_upstream_headers(authorization):
    from codemie.service.integration_gateway.render import render
    from codemie.service.integration_gateway.types import Allow

    wire = to_wire(render(Allow(authorization, Upstream("h.example", 443, True, "/p?q=1")), "/i/s/api/v4/x"))
    headers = {n.lower(): v for n, v in wire.headers}
    assert headers["x-codemie-upstream"] == "h.example:443"
    assert headers["x-codemie-tls"] == "true"
    assert headers["x-codemie-path"] == "/p?q=1"
    assert ("authorization" in headers) is (authorization is not None)


@pytest.mark.parametrize("partial", [None, "false", "true"])
def test_a_body_cut_by_the_reader_is_partial_whatever_the_header_says(partial):
    headers = BASE + ([("x-envoy-auth-partial-body", partial)] if partial is not None else [])
    req = to_e5(headers, b"abc", cut=True)
    assert req.body_complete is False
    assert req.header_names.count("x-envoy-auth-partial-body") == 1


def test_an_uncut_body_keeps_the_header_rule():
    assert to_e5([*BASE, ("x-envoy-auth-partial-body", "false")], b"abc").body_complete is True
    assert to_e5([*BASE, ("x-envoy-auth-partial-body", "false")], b"abc", cut=False).body_complete is True


def test_adapter_object_exposes_the_mapping():
    req = ADAPTER.to_e5([*BASE, ("x-envoy-auth-partial-body", "false")], b"abc", True, "GET")
    assert req.body_complete is False
    answer = HttpAnswer(status=200, headers=(), body=b"", content_type=None)
    assert ADAPTER.to_wire(answer) is answer


UPSTREAM_NAMES = ("x-codemie-upstream", "x-codemie-tls", "x-codemie-path")


def _allow(upstream: Upstream, *extra: tuple[str, str]) -> HttpAnswer:
    return HttpAnswer(
        200, (("Authorization", "Bearer abc"), ("Cache-Control", "no-store"), *extra), None, b"", upstream
    )


def _upstream_headers(answer: HttpAnswer) -> list[tuple[str, str]]:
    return [(n, v) for n, v in answer.headers if n.lower() in UPSTREAM_NAMES]


@pytest.mark.parametrize(
    ("upstream", "expected"),
    [
        (
            Upstream("git.example", 8443, True, "/gl/api/v4/x?a=1"),
            [
                ("x-codemie-upstream", "git.example:8443"),
                ("x-codemie-tls", "true"),
                ("x-codemie-path", "/gl/api/v4/x?a=1"),
            ],
        ),
        (
            Upstream("h", 80, False, "/"),
            [("x-codemie-upstream", "h:80"), ("x-codemie-tls", "false"), ("x-codemie-path", "/")],
        ),
        (
            Upstream("h", 443, True, "/a"),
            [("x-codemie-upstream", "h:443"), ("x-codemie-tls", "true"), ("x-codemie-path", "/a")],
        ),
        (
            Upstream("[::1]", 8443, True, "/a"),
            [("x-codemie-upstream", "[::1]:8443"), ("x-codemie-tls", "true"), ("x-codemie-path", "/a")],
        ),
    ],
)
def test_to_wire_emits_the_upstream_as_three_headers(upstream, expected):
    wire = to_wire(_allow(upstream))
    assert _upstream_headers(wire) == expected
    assert ("Authorization", "Bearer abc") in wire.headers
    assert ("Cache-Control", "no-store") in wire.headers


def test_to_wire_keeps_exactly_one_value_per_upstream_header():
    stale = (
        ("X-Codemie-Upstream", "evil:1"),
        ("x-codemie-tls", "false"),
        ("x-codemie-path", "/x"),
        ("x-codemie-tls", "x"),
    )
    wire = to_wire(_allow(Upstream("git.example", 8443, True, "/gl/a"), *stale))
    assert _upstream_headers(wire) == [
        ("x-codemie-upstream", "git.example:8443"),
        ("x-codemie-tls", "true"),
        ("x-codemie-path", "/gl/a"),
    ]


@pytest.mark.parametrize(
    ("headers", "wire", "expected"),
    [
        ([], "get", "GET"),  # no header: the wire method, upper-cased
        ([("x-codemie-orig-method", "PUT")], "PUT", "PUT"),  # agreeing header
        ([("x-codemie-orig-method", "GET")], "POST", None),  # disagreeing header: denied as malformed
        ([("x-codemie-orig-method", "post")], "POST", None),  # the header is compared as sent
        ([("x-codemie-orig-method", "GET"), ("X-Codemie-Orig-Method", "GET")], "GET", None),  # repeated
        ([("x-codemie-orig-method", "DELETE")], None, "DELETE"),  # no wire request: the header alone
    ],
)
def test_the_method_is_the_wire_method_and_a_disagreeing_header_is_none(headers, wire, expected):
    assert to_e5(headers, b"", wire_method=wire).method == expected


def test_tool_call_header_is_bounded():
    base = to_e5(BASE, b"")
    assert base.tool_call_id is None
    good = to_e5([*BASE, ("X-Tool-Call-Id", "call_1.a:b-c")], b"")
    assert good.tool_call_id == "call_1.a:b-c"
    assert replace(good, tool_call_id=None, header_names=base.header_names) == base
    for headers in (
        [("x-tool-call-id", "a"), ("x-tool-call-id", "b")],
        [("x-tool-call-id", "a" * 129)],
        [("x-tool-call-id", "a b")],
    ):
        req = to_e5([*BASE, *headers], b"")
        assert req.tool_call_id is None
        assert replace(req, header_names=base.header_names) == base
