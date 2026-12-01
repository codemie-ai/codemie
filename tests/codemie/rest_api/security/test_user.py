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
Unit tests for User model
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from codemie.rest_api.security.user import (
    User,
    resolve_default_project,
    resolve_membership_default,
    same_project_name,
)


class TestUserModel:
    """Test cases for User model properties"""

    def test_user_creation_with_defaults(self):
        """Test that user can be created with default values"""
        user = User(id="test_id", username="testuser")

        assert user.id == "test_id"
        assert user.username == "testuser"
        assert user.name == ""
        assert user.roles == []
        assert user.project_names == ['demo']
        assert user.admin_project_names == []
        assert user.picture == ""
        assert user.knowledge_bases == []
        # user_type defaults to 'regular' when not specified (see user.py line 20)
        assert user.user_type == 'regular'
        assert user.auth_token is None

    def test_user_creation_with_all_fields(self):
        """Test that user can be created with all fields specified"""
        user = User(
            id="test_id",
            username="testuser",
            name="Test User",
            roles=["admin", "user"],
            project_names=["app1", "app2"],
            admin_project_names=["app1"],
            picture="http://example.com/pic.jpg",
            knowledge_bases=["kb1", "kb2"],
            user_type="external",
            auth_token="token123",
        )

        assert user.id == "test_id"
        assert user.username == "testuser"
        assert user.name == "Test User"
        assert user.roles == ["admin", "user"]
        assert user.project_names == ["app1", "app2"]
        assert user.admin_project_names == ["app1"]
        assert user.picture == "http://example.com/pic.jpg"
        assert user.knowledge_bases == ["kb1", "kb2"]
        assert user.user_type == "external"
        assert user.auth_token == "token123"

    def test_client_access_token_defaults_to_none(self):
        user = User(id="test_id", username="testuser")
        assert user.client_access_token is None

    def test_token_fields_excluded_from_serialization(self):
        """auth_token and client_access_token must never appear in dumps."""
        user = User(
            id="test_id",
            username="testuser",
            auth_token="user-secret-token",
            client_access_token="client-secret-token",
        )

        dumped = user.model_dump()
        assert "auth_token" not in dumped
        assert "client_access_token" not in dumped

        json_str = user.model_dump_json()
        assert "user-secret-token" not in json_str
        assert "client-secret-token" not in json_str


class TestIsExternalUser:
    """Test cases for is_external_user property"""

    def test_is_external_user_when_user_type_external(self):
        """Test that is_external_user returns True for external user type"""
        user = User(id="test", username="test", user_type="external")
        assert user.is_external_user is True

    def test_is_external_user_when_user_type_internal(self):
        """Test that is_external_user checks if user_type equals 'external'"""
        user = User(id="test", username="test", user_type="internal")
        assert user.is_external_user is False

    def test_is_external_user_when_user_type_none(self):
        """Test that is_external_user returns False when user_type is None"""
        user = User(id="test", username="test", user_type=None)
        assert user.is_external_user is False

    def test_is_external_user_when_user_type_not_set(self):
        """Test that is_external_user returns False when user_type is not provided"""
        user = User(id="test", username="test")
        assert user.is_external_user is False

    def test_is_external_user_when_user_type_service_account(self):
        """Test that is_external_user returns False for service_account user type"""
        user = User(id="test", username="test", user_type="service_account")
        assert user.is_external_user is False


class TestUserProperties:
    """Test cases for various User properties"""

    def test_full_name_prioritizes_name_over_username(self):
        """Test that full_name returns name when both name and username are set"""
        user = User(id="123", username="testuser", name="Test Name")
        assert user.full_name == "Test Name"

    def test_full_name_uses_name_when_username_empty(self):
        """Test that full_name returns name when username is empty"""
        user = User(id="123", username="", name="Test Name")
        assert user.full_name == "Test Name"

    def test_full_name_uses_id_when_both_empty(self):
        """Test that full_name returns id when both username and name are empty"""
        user = User(id="123", username="", name="")
        assert user.full_name == "123"

    def test_is_demo_user_when_demo_role_present(self):
        """Test that is_demo_user returns True when demo_user role is present"""
        user = User(id="test", username="test", roles=["demo_user", "other"])
        assert user.is_demo_user is True

    def test_is_demo_user_when_demo_role_absent(self):
        """Test that is_demo_user returns False when demo_user role is not present"""
        user = User(id="test", username="test", roles=["admin", "user"])
        assert user.is_demo_user is False

    def test_current_project_returns_first_application(self):
        """Test that current_project returns first application"""
        user = User(id="test", username="test", project_names=["app1", "app2"])
        assert user.current_project == "app1"

    def test_current_project_returns_demo_when_no_applications(self):
        """Test that current_project returns DEMO_PROJECT when applications is empty"""
        user = User(id="test", username="test", project_names=[])
        # Should return first from default applications
        assert user.current_project in ["demo", "codemie"]

    def test_current_project_returns_default_project_when_set(self):
        """default_project wins over project_names order when set."""
        user = User(id="test", username="test", project_names=["zebra", "app1"], default_project="app1")
        assert user.current_project == "app1"

    def test_current_project_is_deterministic_regardless_of_project_names_order(self):
        """Without a default, current_project picks deterministically (sorted), not insertion order."""
        user_a = User(id="test", username="test", project_names=["zebra", "app1"])
        user_b = User(id="test", username="test", project_names=["app1", "zebra"])
        assert user_a.current_project == user_b.current_project == "app1"

    def test_current_project_ignores_falsy_default_project(self):
        """An explicit None/empty default_project falls through to the deterministic pick."""
        user = User(id="test", username="test", project_names=["zebra", "app1"], default_project=None)
        assert user.current_project == "app1"

    def test_current_project_prefers_personal_project_without_default(self):
        """No default: the personal (email-named) membership wins over any alphabetical pick."""
        for names in (["alpha", "u@example.com", "zeta"], ["zeta", "alpha", "u@example.com"]):
            user = User(id="test", username="test", email="u@example.com", project_names=names)
            assert user.current_project == "u@example.com"

    @pytest.mark.parametrize(
        "project_names,expected",
        [
            (["alpha", "jdoe"], "alpha"),
            (["alpha", "jdoe", "j@example.com"], "j@example.com"),
            (["zeta", "alpha"], "alpha"),
        ],
        ids=["username-workspace-is-not-special", "email-project", "first-by-name"],
    )
    def test_effective_default_resolves_without_username_workspace_rule(self, project_names, expected):
        user = User(id="test", username="jdoe", email="j@example.com", project_names=project_names)
        assert user.effective_default_project() == expected

    def test_effective_default_prefers_the_stored_default(self):
        user = User(id="test", email="j@example.com", project_names=["alpha", "beta"], default_project="beta")
        assert user.effective_default_project() == "beta"

    def test_current_project_keeps_the_first_project_by_name(self):
        user = User(id="test", username="jdoe", email="j@example.com", project_names=["alpha", "jdoe"])
        assert user.current_project == "alpha"

    def test_current_project_default_beats_personal_project(self):
        user = User(
            id="test",
            username="test",
            email="u@example.com",
            project_names=["u@example.com", "philips-hr"],
            default_project="philips-hr",
        )
        assert user.current_project == "philips-hr"

    @patch('codemie.rest_api.security.user.config.ENV', 'production')
    @patch('codemie.rest_api.security.user.config.ADMIN_USER_ID', None)
    @patch('codemie.rest_api.security.user.config.ADMIN_ROLE_NAME', 'admin')
    def test_has_access_to_application_for_regular_user(self):
        """Test that has_access_to_application works for regular users"""
        user = User(id="test", username="test", project_names=["app1", "app2"])
        assert user.has_access_to_application("app1") is True
        assert user.has_access_to_application("app3") is False

    @patch('codemie.rest_api.security.user.config.ENV', 'production')
    @patch('codemie.rest_api.security.user.config.ADMIN_USER_ID', None)
    @patch('codemie.rest_api.security.user.config.ADMIN_ROLE_NAME', 'admin')
    def test_has_access_to_application_for_application_admin_only(self):
        """Test that application admin has access even if application is not in their applications list"""
        user = User(id="test", username="test", project_names=["app1"], admin_project_names=["app2", "app3"], roles=[])
        # User has regular access to app1
        assert user.has_access_to_application("app1") is True
        # User has admin access to app2 and app3, even though not in applications list
        assert user.has_access_to_application("app2") is True
        assert user.has_access_to_application("app3") is True
        # User has no access to app4
        assert user.has_access_to_application("app4") is False

    @patch('codemie.rest_api.security.user.config.ENV', 'production')
    @patch('codemie.rest_api.security.user.config.ADMIN_USER_ID', None)
    @patch('codemie.rest_api.security.user.config.ADMIN_ROLE_NAME', 'admin')
    def test_has_access_to_application_for_application_admin_without_regular_applications(self):
        """Test that application admin has access when they have no applications but only applications_admin"""
        user = User(id="test", username="test", project_names=[], admin_project_names=["app1"], roles=[])
        # User should have access to app1 via application admin
        assert user.has_access_to_application("app1") is True
        # User should not have access to app2
        assert user.has_access_to_application("app2") is False

    @patch('codemie.rest_api.security.user.config.ENV', 'production')
    @patch('codemie.rest_api.security.user.config.ADMIN_USER_ID', None)
    @patch('codemie.rest_api.security.user.config.ADMIN_ROLE_NAME', 'admin')
    def test_has_access_to_kb_for_regular_user(self):
        """Test that has_access_to_kb works for regular users"""
        user = User(id="test", username="test", knowledge_bases=["kb1", "kb2"])
        assert user.has_access_to_kb("kb1") is True
        assert user.has_access_to_kb("kb3") is False

    def test_is_application_admin(self):
        """Test that is_application_admin checks applications_admin list"""
        user = User(id="test", username="test", admin_project_names=["app1"])
        assert user.is_application_admin("app1") is True
        assert user.is_application_admin("app2") is False


class TestResolveIsAdmin:
    @pytest.fixture
    def non_local(self, monkeypatch):
        monkeypatch.setattr("codemie.rest_api.security.user.config.ENV", "production")
        monkeypatch.setattr("codemie.rest_api.security.user.config.ADMIN_USER_ID", "admin-id")
        monkeypatch.setattr("codemie.rest_api.security.user.config.ADMIN_ROLE_NAME", "admin")

    def test_db_supplied_non_admin_stays_non_admin_whatever_admin_config_says(self, non_local):
        user = User(id="admin-id", roles=["admin"], is_admin=False)
        assert user.is_admin is False

    def test_db_supplied_admin_stays_admin(self, non_local):
        assert User(id="someone", is_admin=True).is_admin is True

    def test_maintainer_is_admin(self, non_local):
        assert User(id="someone", is_maintainer=True).is_admin is True

    def test_local_env_makes_every_user_admin(self, monkeypatch):
        monkeypatch.setattr("codemie.rest_api.security.user.config.ENV", "local")
        assert User(id="someone", is_admin=False).is_admin is True


class TestUserAsUserModel:
    """Test cases for as_user_model method"""

    def test_as_user_model_returns_user_entity(self):
        """Test that as_user_model returns UserEntity with correct fields"""
        user = User(id="123", username="testuser", name="Test Name")
        user_entity = user.as_user_model()

        assert user_entity.user_id == "123"
        assert user_entity.username == "testuser"
        assert user_entity.name == "Test Name"


class TestResolveDefaultProject:
    """Effective default when none is stored: personal, then first by name (EPMCDME-15738)."""

    @pytest.mark.parametrize(
        "names,stored,email,expected",
        [
            (["zeta", "alpha", "u@example.com"], "zeta", "u@example.com", "zeta"),
            (["zeta", "alpha", "u@example.com"], None, "u@example.com", "u@example.com"),
            (["zeta", "alpha"], None, "u@example.com", "alpha"),
            (["zeta", "alpha"], None, None, "alpha"),
            (["zeta", "alpha"], "", "u@example.com", "alpha"),
            ([], None, "u@example.com", None),
        ],
        ids=["stored", "personal", "alphabetical", "no-email", "empty-stored", "no-projects"],
    )
    def test_resolution_order(self, names, stored, email, expected):
        assert resolve_default_project(names, stored, email) == expected

    def test_alphabetical_pick_ignores_input_order(self):
        assert resolve_default_project(["b", "a", "c"], None, None) == resolve_default_project(["c", "a"], None, None)

    def test_membership_rows_use_stored_flag(self):
        rows = [
            SimpleNamespace(project_name="u@example.com", is_default=False),
            SimpleNamespace(project_name="zeta", is_default=True),
        ]
        assert resolve_membership_default(rows, "u@example.com") == "zeta"

    def test_membership_rows_fall_back_without_stored_flag(self):
        rows = [
            SimpleNamespace(project_name="zeta", is_default=False),
            SimpleNamespace(project_name="alpha", is_default=False),
        ]
        assert resolve_membership_default(rows, "u@example.com") == "alpha"
        assert resolve_membership_default(iter(rows), None) == "alpha"


class TestSameProjectName:
    """Project names compare case-insensitively (EPMCDME-16625)."""

    @pytest.mark.parametrize(
        "a,b,expected",
        [
            ("Team-A", "team-a", True),
            ("u@example.com", "U@Example.COM", True),
            ("a", "b", False),
            ("", "", False),
            (None, "a", False),
            ("a", None, False),
        ],
    )
    def test_same_project_name(self, a, b, expected):
        from codemie.rest_api.security.user import same_project_name

        assert same_project_name(a, b) is expected

    def test_resolve_default_project_matches_email_case_insensitively(self):
        names = ["1-alpha", "Dmytro_Bondarenko5@EPAM.com"]
        assert resolve_default_project(names, None, "dmytro_bondarenko5@epam.com") == "Dmytro_Bondarenko5@EPAM.com"


class TestCaseInsensitivePersonalProject:
    """EPMCDME-16566: a personal project differing from the email only by case is the same project."""

    REAL = "Mixed.Case@epam.com"
    ORPHAN = "mixed.case@epam.com"

    def test_same_project_name_ignores_case(self):
        assert same_project_name("Foo@x.com", "foo@x.com")
        assert not same_project_name(None, "a")
        assert not same_project_name("", "")
        assert not same_project_name("a", "b")

    def test_mixed_case_member_matches_lowercase_email(self):
        assert resolve_default_project([self.REAL], None, self.ORPHAN) == self.REAL

    def test_mixed_case_email_resolves_real_project_over_lowercase_orphan(self):
        assert resolve_default_project([self.REAL, self.ORPHAN], None, self.ORPHAN) == self.REAL

    def test_stored_default_orphan_name_resolves_real_project(self):
        assert resolve_default_project([self.ORPHAN, self.REAL], self.ORPHAN, self.ORPHAN) == self.REAL

    def test_stored_default_not_in_names_is_returned_unchanged(self):
        assert resolve_default_project(["a"], "zzz", self.ORPHAN) == "zzz"

    def test_exact_case_unchanged(self):
        assert resolve_default_project(["foo@x.com", "alpha"], None, "foo@x.com") == "foo@x.com"

    def test_membership_default_prefers_real_row(self):
        rows = [
            SimpleNamespace(project_name=self.REAL, is_default=False),
            SimpleNamespace(project_name=self.ORPHAN, is_default=True),
        ]
        assert resolve_membership_default(rows, self.ORPHAN) == self.REAL
