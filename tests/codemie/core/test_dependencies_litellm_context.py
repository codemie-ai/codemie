# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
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

"""
Tests for LiteLLM context functionality in core dependencies module.
"""

import contextvars
import contextlib

import pytest

from codemie.core.dependecies import (
    set_litellm_context,
    litellm_context,
)
from codemie.rest_api.models.settings import LiteLLMContext, LiteLLMCredentials


class TestSetLiteLLMContext:
    """Test suite for set_litellm_context function."""

    def setUp(self):
        """Clean up context variables before each test."""
        # Clear the context variable
        with contextlib.suppress(LookupError):
            litellm_context.delete()

    def test_set_valid_litellm_context(self):
        """Test setting a valid LiteLLM context."""
        # Arrange
        credentials = LiteLLMCredentials(api_key="test-key", url="https://test.com")
        context = LiteLLMContext(credentials=credentials, current_project="test-project")

        # Act
        set_litellm_context(context)

        # Assert
        stored_context = litellm_context.get()
        assert stored_context == context
        assert stored_context.current_project == "test-project"
        assert stored_context.credentials.api_key == "test-key"

    def test_set_litellm_context_overwrites_existing(self):
        """Test that setting context overwrites existing context."""
        # Arrange
        old_credentials = LiteLLMCredentials(api_key="old-key", url="https://old.com")
        old_context = LiteLLMContext(credentials=old_credentials, current_project="old-project")
        litellm_context.set(old_context)

        new_credentials = LiteLLMCredentials(api_key="new-key", url="https://new.com")
        new_context = LiteLLMContext(credentials=new_credentials, current_project="new-project")

        # Act
        set_litellm_context(new_context)

        # Assert
        stored_context = litellm_context.get()
        assert stored_context == new_context
        assert stored_context.current_project == "new-project"
        assert stored_context.credentials.api_key == "new-key"

    def test_litellm_context_isolation_between_contexts(self):
        """Test that LiteLLM context is properly isolated between different execution contexts."""
        # This test simulates how context variables work in different async contexts

        # Arrange
        context1 = LiteLLMContext(
            credentials=LiteLLMCredentials(api_key="key1", url="https://test1.com"), current_project="project1"
        )
        context2 = LiteLLMContext(
            credentials=LiteLLMCredentials(api_key="key2", url="https://test2.com"), current_project="project2"
        )

        # Act & Assert in first context
        set_litellm_context(context1)
        stored_context1 = litellm_context.get()
        assert stored_context1 == context1

        # Simulate context switch (in real async code this would be automatic)
        ctx = contextvars.copy_context()

        def test_in_new_context():
            # In new context, context should be copied from parent
            current_context = litellm_context.get(None)
            # Context variables are copied to new contexts, so we should see context1
            assert current_context == context1

            # Set new context in the copied context
            set_litellm_context(context2)
            stored_context2 = litellm_context.get()
            assert stored_context2 == context2
            assert stored_context2.current_project == "project2"

        ctx.run(test_in_new_context)

        # Original context should still be available and unchanged
        stored_context_after = litellm_context.get()
        assert stored_context_after == context1


class TestScopedLLMContext:
    """EPMCDME-16625: a nested asset's attribution must not outlive it in the caller's context."""

    def test_restores_previous_context_after_nested_set(self):
        from codemie.core.dependecies import get_current_project, scoped_llm_context, set_litellm_context

        set_litellm_context(LiteLLMContext(credentials=None, current_project="parent"))

        with scoped_llm_context():
            set_litellm_context(LiteLLMContext(credentials=None, current_project="child"))
            assert get_current_project() == "child"

        assert get_current_project() == "parent"

    def test_restores_on_exception(self):
        from codemie.core.dependecies import get_current_project, scoped_llm_context, set_litellm_context

        set_litellm_context(LiteLLMContext(credentials=None, current_project="parent"))

        with contextlib.suppress(RuntimeError), scoped_llm_context():
            set_litellm_context(LiteLLMContext(credentials=None, current_project="child"))
            raise RuntimeError("boom")

        assert get_current_project() == "parent"

    def test_restores_unset_context(self):
        from codemie.core.dependecies import litellm_context, scoped_llm_context, set_litellm_context

        def run():
            with scoped_llm_context():
                set_litellm_context(LiteLLMContext(credentials=None, current_project="child"))
            return litellm_context.get(None)

        assert contextvars.Context().run(run) is None


class TestPersonalBudgetIdentity:
    """EPMCDME-16625 D9: web LLM calls use the same personal customer id as the CLI and budget provisioning."""

    _CURRENT_USER = "codemie.rest_api.security.user_context.get_current_user"

    @staticmethod
    def _resolve(value):
        from types import SimpleNamespace
        from unittest.mock import patch

        from codemie.core.dependecies import _resolve_username

        user = SimpleNamespace(username="alice", email="alice@example.com")
        with patch(TestPersonalBudgetIdentity._CURRENT_USER, return_value=user):
            return _resolve_username(value)

    def test_auth_time_email_is_replaced_by_the_username(self):
        assert self._resolve("alice@example.com") == "alice"

    def test_unknown_logging_identity_resolves_to_the_username(self):
        assert self._resolve("-") == "alice"

    def test_other_identity_is_kept(self):
        assert self._resolve("bob") == "bob"


class TestScopedLLMContextIsolation:
    """CR-002: in-place attribution changes inside the scope never reach the parent's context object."""

    def test_in_place_mutation_inside_the_scope_does_not_leak(self):
        from codemie.core.dependecies import get_current_project, litellm_context, scoped_llm_context

        parent = LiteLLMContext(credentials=None, current_project="parent")
        litellm_context.set(parent)

        with scoped_llm_context():
            litellm_context.get().current_project = "mutated-by-nested-build"

        assert parent.current_project == "parent"
        assert get_current_project() == "parent"


class TestTheReportedProject:
    """Metrics name the project that paid or, when the personal budget paid, the one a member named."""

    @pytest.mark.parametrize(
        "current_project, kind, named_project, expected",
        [
            pytest.param("u@example.com", "personal", "team-a", "team-a", id="personal_pays_for_a_named_project"),
            pytest.param("u@example.com", "personal", None, "u@example.com", id="personal_pays_and_none_was_named"),
            pytest.param("team-d", "default_project", "team-a", "team-d", id="the_default_project_pays"),
            pytest.param("team-a", None, "team-a", "team-a", id="the_named_project_pays"),
        ],
    )
    def test_get_current_project(self, current_project, kind, named_project, expected):
        from codemie.core.dependecies import get_current_project

        context = LiteLLMContext(
            credentials=None,
            current_project=current_project,
            budget_fallback_kind=kind,
            named_project=named_project,
        )
        token = litellm_context.set(context)
        try:
            assert get_current_project() == expected
        finally:
            litellm_context.reset(token)
