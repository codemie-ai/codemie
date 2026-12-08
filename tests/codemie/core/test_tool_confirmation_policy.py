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

"""The shared tool-call policy leaf: the policy enum, the confirmation decision and the HTTP safe-method rule."""

import pytest

from codemie.core.tool_confirmation_policy import (
    SAFE_HTTP_METHODS,
    ToolCallPolicy,
    call_is_safe,
    http_method_is_safe,
    needs_confirmation,
)


def _boom() -> bool:
    raise AssertionError("is_safe must not be called")


@pytest.mark.parametrize("safe", [True, False])
def test_ask_always_asks_without_calling_is_safe(safe):
    assert needs_confirmation(ToolCallPolicy.ASK_FOR_APPROVAL, _boom) is True
    assert needs_confirmation(ToolCallPolicy.ASK_FOR_APPROVAL, lambda: safe) is True


@pytest.mark.parametrize(("safe", "expected"), [(True, False), (False, True)])
def test_approve_for_me_asks_only_when_unsafe(safe, expected):
    assert needs_confirmation(ToolCallPolicy.APPROVE_FOR_ME, lambda: safe) is expected


def test_auto_never_asks_without_calling_is_safe():
    assert needs_confirmation(ToolCallPolicy.AUTO_APPROVE, _boom) is False


def test_unrecognised_policy_does_not_ask():
    assert needs_confirmation("garbage", _boom) is False  # type: ignore[arg-type]


def test_call_is_safe_without_callable_is_unsafe():
    assert call_is_safe(None, {}) is False
    assert call_is_safe("not callable", {}) is False


def test_call_is_safe_calls_predicate_with_args():
    assert call_is_safe(lambda args: args["x"], {"x": 1}) is True
    assert call_is_safe(lambda args: args["x"], {"x": 0}) is False


def test_http_method_is_safe_is_exact_upper_case():
    assert frozenset({"GET", "HEAD", "OPTIONS"}) == SAFE_HTTP_METHODS
    assert http_method_is_safe("GET") is True
    assert http_method_is_safe("get") is False
    assert http_method_is_safe("POST") is False


def test_policy_values_and_strictness():
    assert ToolCallPolicy.ASK_FOR_APPROVAL.value == "ask_for_approval"
    assert ToolCallPolicy.AUTO_APPROVE.value == "auto_approve"
    assert ToolCallPolicy.APPROVE_FOR_ME.value == "approve_for_me"
    assert ToolCallPolicy.stricter(ToolCallPolicy.AUTO_APPROVE, ToolCallPolicy.APPROVE_FOR_ME) is (
        ToolCallPolicy.APPROVE_FOR_ME
    )
