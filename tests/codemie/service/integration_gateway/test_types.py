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

import base64
import hashlib
import json

import pytest

from codemie.service.integration_gateway.contract.loader import contract_path, validator
from codemie.service.integration_gateway.types import (
    Allow,
    Deny,
    DecisionKind,
    DenyReason,
    E5Request,
    HttpAnswer,
    Upstream,
    VerifiedIdentity,
)

# Built at runtime so the fixture literal does not read as a credential to gitleaks.
TOKEN = "-".join(('tok', 'SECRET', '123'))
CRED = "Bearer cred-SECRET-456"
BODY = b"body-SECRET-789"


def _request(**kw) -> E5Request:
    base = {
        "caller_token": TOKEN,
        "route_id": "r1",
        "method": "GET",
        "raw_path": "/a",
        "header_names": ("host",),
        "body_prefix": BODY,
        "body_complete": True,
    }
    base.update(kw)
    return E5Request(**base)


def _assert_clean(text: str) -> None:
    for secret in (TOKEN, CRED, BODY.decode(), base64.b64encode(BODY).decode()):
        assert secret not in text


def test_deny_reason_has_exactly_eleven_values():
    assert {r.value for r in DenyReason} == {
        "unknown_route",
        "bad_path",
        "no_integration",
        "write_denied",
        "approval_required",
        "invalid_caller",
        "revoked",
        "internal",
        "unavailable",
        "consent_required",
        "public_host_not_allowed",
    }
    assert len(DenyReason) == 11


def test_e5_reason_enum_pins_every_deny_reason():
    """AC10: the E5 schema's reason enum is exactly the deny reasons, `consent_required` included."""
    schema = json.loads(contract_path("schemas/v1/e5.schema.json").read_text())
    assert schema["$defs"]["reason"]["enum"] == [r.value for r in DenyReason]


def test_e5_request_repr_and_str_hide_token_and_body():
    req = _request()
    for text in (repr(req), str(req)):
        _assert_clean(text)
        assert f"len={len(BODY)} sha256={hashlib.sha256(BODY).hexdigest()}" in text
    assert str(req) == repr(req)


def test_e5_request_repr_drops_query_values():
    req = _request(raw_query="service=git-upload-pack&private_token=SECRET-QUERY-1;job_token=SECRET-QUERY-2&flag")
    for text in (repr(req), str(req)):
        assert "SECRET-QUERY" not in text
        assert "service&private_token&job_token&flag" in text
    assert "raw_query=None" in repr(_request(raw_query=None))


def test_allow_repr_hides_authorization():
    allow = Allow(authorization=CRED)
    _assert_clean(repr(allow))
    _assert_clean(str(allow))


def test_http_answer_repr_masks_authorization_and_body():
    ans = HttpAnswer(
        status=200,
        headers=(("authorization", CRED), ("Cache-Control", "no-store")),
        content_type=None,
        body=BODY,
    )
    for text in (repr(ans), str(ans)):
        _assert_clean(text)
        assert "no-store" in text
        assert f"len={len(BODY)}" in text


def test_http_answer_masks_authorization_case_insensitively():
    ans = HttpAnswer(status=200, headers=(("AUTHORIZATION", CRED),), content_type=None, body=b"")
    assert CRED not in repr(ans)


def test_e5_request_body_complete_is_required():
    with pytest.raises(TypeError):
        E5Request(header_names=(), body_prefix=b"")  # type: ignore[call-arg]


def test_e5_request_to_json_validates_against_schema():
    data = _request().to_json()
    assert data["body_prefix"] == base64.b64encode(BODY).decode()
    assert data["header_names"] == ["host"]
    validator("e5.schema.json#/$defs/request").validate(data)
    minimal = E5Request(header_names=(), body_prefix=b"", body_complete=False).to_json()
    validator("e5.schema.json#/$defs/request").validate(minimal)


def test_allow_and_deny_to_json_validate_against_schema():
    v = validator("e5.schema.json#/$defs/answer")
    assert Allow(authorization=CRED).to_json() == {
        "decision": "allow",
        "kind": "allow+credential",
        "authorization": CRED,
    }
    v.validate(Allow(authorization=CRED).to_json())
    d = Deny(DenyReason.WRITE_DENIED, "no")
    assert "approval_id" not in d.to_json()
    v.validate(d.to_json())
    d2 = Deny(DenyReason.APPROVAL_REQUIRED, "wait", approval_id="ap1")
    assert d2.to_json()["approval_id"] == "ap1"
    assert d2.to_json()["reason"] == "approval_required"
    v.validate(d2.to_json())


def test_verified_identity_fields():
    ident = VerifiedIdentity(kind="k", iss="i", sub="s", aud=("a",), exp=1, claims={"x": 1})
    assert ident.sub == "s"


UPSTREAM = Upstream("git.example", 8443, True, "/gl/api/v4/x?a=1&private_token=SECRET-QUERY-3")


def test_allow_with_an_upstream_to_json_carries_the_neutral_fields_and_validates():
    data = Allow(authorization=CRED, upstream=UPSTREAM).to_json()
    assert data == {
        "decision": "allow",
        "kind": "allow+credential",
        "authorization": CRED,
        "upstream_host": "git.example",
        "upstream_port": 8443,
        "tls": True,
        "path": "/gl/api/v4/x?a=1&private_token=SECRET-QUERY-3",
    }
    validator("e5.schema.json#/$defs/answer").validate(data)


def test_allow_without_an_upstream_has_none_and_no_upstream_fields():
    assert Allow(authorization=CRED).upstream is None
    assert set(Allow(authorization=CRED).to_json()) == {"decision", "kind", "authorization"}


def test_allow_without_authorization_has_kind_allow_and_validates():
    allow = Allow(None, UPSTREAM)
    assert allow.authorization is None
    assert allow.kind is DecisionKind.ALLOW
    data = allow.to_json()
    assert data["kind"] == "allow"
    assert "authorization" not in data
    validator("e5.schema.json#/$defs/answer").validate(data)


def test_allow_with_authorization_has_kind_allow_credential():
    assert Allow(CRED).kind is DecisionKind.ALLOW_CREDENTIAL


def test_deny_kinds():
    assert Deny(DenyReason.APPROVAL_REQUIRED, "m").kind is DecisionKind.APPROVAL_REQUIRED
    for reason in DenyReason:
        if reason is not DenyReason.APPROVAL_REQUIRED:
            assert Deny(reason, "m").kind is DecisionKind.DENY


def test_schema_ties_authorization_to_the_kind():
    v = validator("e5.schema.json#/$defs/answer")
    assert not v.is_valid({"decision": "allow", "kind": "allow"} | {"authorization": CRED})
    assert not v.is_valid({"decision": "allow", "kind": "allow+credential"})
    assert not v.is_valid({"decision": "allow", "authorization": CRED})


def test_upstream_repr_keeps_query_names_only():
    for text in (repr(UPSTREAM), repr(Allow(CRED, UPSTREAM)), repr(HttpAnswer(200, (), None, b"", UPSTREAM))):
        assert "SECRET-QUERY" not in text
        assert "/gl/api/v4/x?a&private_token" in text
        _assert_clean(text)


def test_http_answer_upstream_defaults_to_none():
    assert HttpAnswer(200, (), None, b"").upstream is None


def test_schema_refuses_a_partial_upstream_on_an_allow():
    data = Allow(authorization=CRED, upstream=UPSTREAM).to_json()
    del data["upstream_port"]
    assert not validator("e5.schema.json#/$defs/answer").is_valid(data)


def test_to_json_with_tool_call_id_validates():
    v = validator("e5.schema.json#/$defs/request")
    tagged = _request(tool_call_id="call_1").to_json()
    assert tagged["tool_call_id"] == "call_1"
    v.validate(tagged)
    assert "tool_call_id" not in _request().to_json()
    assert "call_1" in repr(_request(tool_call_id="call_1"))
