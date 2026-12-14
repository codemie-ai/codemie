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

"""Refusal text for an unknown host: names the host, why it is refused and what to ask, on one line, bounded."""

from __future__ import annotations

import json

from codemie.service.integration_gateway.candidates import PublicHost, candidate_at, match
from codemie.service.integration_gateway.public_hosts import origin_of
from codemie.service.integration_gateway.refusal import unknown_host_refusal
from codemie.service.integration_gateway.render import render
from codemie.service.integration_gateway.types import Deny, DenyReason

API = "/i/gl-1/api/v4/projects"
GIT = "/i/gl-1/g/r.git/info/refs"


def test_no_integration_names_the_host_why_and_what_to_ask():
    text = unknown_host_refusal("no_integration", "evil.example")
    assert "evil.example" in text
    assert "no integration" in text
    assert "public host" in text
    assert "add an integration" in text
    assert "session's configuration" in text


def test_outside_groups_names_the_host_why_and_what_to_ask():
    text = unknown_host_refusal("outside_groups", "docs.example")
    assert "docs.example" in text
    assert "outside this session's groups" in text
    assert "public host group" in text
    assert "session's configuration" in text


def test_newline_host_comes_out_on_one_line_with_a_placeholder():
    text = unknown_host_refusal("no_integration", "a\nb.example")
    assert "\n" not in text
    assert "\r" not in text
    assert "a?b.example" in text


def test_ten_kilobyte_host_is_bounded():
    text = unknown_host_refusal("no_integration", "x" * 10_240)
    assert len(text) < 1_000
    assert "x" * 254 not in text


def test_non_hostname_characters_become_the_placeholder():
    text = unknown_host_refusal("outside_groups", "ex ample/<x>")
    assert "ex?ample??x?" in text


def test_match_refusal_for_an_unknown_address_names_the_normalised_host():
    owner = PublicHost("known.example", origin_of("known.example"))
    candidates = [candidate_at(owner, owner.origin, owner.base_path)]
    result = match(candidates, "Other.Example/path")
    assert isinstance(result, Deny)
    assert result.reason is DenyReason.NO_INTEGRATION
    assert "other.example" in result.message
    assert "\n" not in result.message


def test_refusal_is_one_text_line_on_a_git_path():
    message = unknown_host_refusal("no_integration", "a\nb.example")
    answer = render(Deny(DenyReason.NO_INTEGRATION, message), GIT)
    assert answer.body.decode() == f"no_integration: {message}\n"


def test_refusal_is_the_json_message_on_an_api_path():
    message = unknown_host_refusal("outside_groups", "docs.example")
    answer = render(Deny(DenyReason.PUBLIC_HOST_NOT_ALLOWED, message), API)
    assert json.loads(answer.body)["message"] == message


def test_newline_host_is_one_line_in_the_json_form():
    message = unknown_host_refusal("outside_groups", "a\nb.example")
    rendered = json.loads(render(Deny(DenyReason.PUBLIC_HOST_NOT_ALLOWED, message), API).body)["message"]
    assert "\n" not in rendered
    assert "\r" not in rendered
    assert "a?b.example" in rendered


def test_newline_host_is_one_line_in_the_git_form():
    message = unknown_host_refusal("outside_groups", "a\nb.example")
    body = render(Deny(DenyReason.PUBLIC_HOST_NOT_ALLOWED, message), GIT).body.decode()
    assert body.count("\n") == 1
    assert body.endswith("\n")
    assert "a?b.example" in body


def test_ten_kilobyte_host_is_bounded_in_the_json_form():
    message = unknown_host_refusal("no_integration", "x" * 10_240)
    rendered = json.loads(render(Deny(DenyReason.NO_INTEGRATION, message), API).body)["message"]
    assert len(rendered) < 1_000
    assert "x" * 254 not in rendered


def test_ten_kilobyte_host_is_bounded_in_the_git_form():
    message = unknown_host_refusal("no_integration", "x" * 10_240)
    body = render(Deny(DenyReason.NO_INTEGRATION, message), GIT).body.decode()
    assert body.count("\n") == 1
    assert len(body) < 1_000
    assert "x" * 254 not in body
