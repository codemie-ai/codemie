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

from hashlib import sha256

import pytest

from codemie.service.integration_gateway.audit import (
    credential_fingerprint,
    method_for_audit,
    request_id_for_audit,
    trace_id_from,
)

TRACE = "0af7651916cd43dd8448eb211c80319c"


def test_fingerprint_is_sha256_prefix_of_the_raw_secret():
    secret = "glpat" + "-x"
    assert credential_fingerprint(secret) == "sha256:" + sha256(secret.encode()).hexdigest()[:16]


def test_trace_id_from_valid_traceparent():
    assert trace_id_from(f"00-{TRACE}-b7ad6b7169203331-01") == TRACE


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "garbage",
        f"00-{TRACE}-b7ad6b7169203331",
        f"00-{'0' * 32}-b7ad6b7169203331-01",
        f"00-{TRACE[:-1]}-b7ad6b7169203331-01",
        f"00-{TRACE.upper()}-b7ad6b7169203331-01",
    ],
)
def test_trace_id_from_malformed_is_none(value):
    assert trace_id_from(value) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("req-1.a:b_c", "req-1.a:b_c"),
        ("a" * 128, "a" * 128),
        ("a" * 129, None),
        ("bad id", None),
        ("", None),
        (None, None),
    ],
)
def test_request_id_for_audit(value, expected):
    assert request_id_for_audit(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [("GET", "GET"), ("M-SEARCH", "M-SEARCH"), ("A" * 17, None), ("G ET", None), ("", None), (None, None)],
)
def test_method_for_audit(value, expected):
    assert method_for_audit(value) == expected


def test_audit_record_applies_the_bounded_field_rules():
    from codemie.service.integration_gateway.audit import audit_record

    first = audit_record(
        "deny",
        time="2026-11-19T10:00:00+00:00",
        source="authz",
        caller=None,
        method="BAD METHOD",
        request_id="bad id!",
        traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01",
        reason="internal",
    )
    second = audit_record("alert", time="t", source="platform", caller=None, request_id="req-1")

    assert (first.decision, first.source, first.reason) == ("deny", "authz", "internal")
    assert first.method is None and first.request_id is None
    assert first.trace_id == "a" * 32
    assert (second.request_id, second.method, second.trace_id, second.url, second.route) == (
        "req-1",
        None,
        None,
        None,
        None,
    )
    assert first.id != second.id


def test_alerts_row_has_no_tool_call_id():
    from codemie.service.integration_gateway.audit import audit_record

    alert = audit_record("alert", time="t", source="platform", caller=None, request_id="req-1")
    tagged = audit_record("deny", time="t", source="authz", caller=None, tool_call_id="tc-1")
    unbounded = audit_record("deny", time="t", source="authz", caller=None, tool_call_id="bad id!")

    assert alert.tool_call_id is None
    assert tagged.tool_call_id == "tc-1"
    assert unbounded.tool_call_id is None


def test_bounded_id_is_the_request_id_rule():
    from codemie.service.integration_gateway.audit import bounded_id

    assert bounded_id("a.b:c-d_1") == "a.b:c-d_1"
    assert bounded_id("a" * 129) is None
    assert bounded_id("a b") is None
    assert bounded_id(None) is None
