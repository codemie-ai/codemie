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

"""Unit tests for the user-management startup helpers in main.py"""

from __future__ import annotations

from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from codemie.configs import config
from codemie.rest_api import main


@contextmanager
def _session():
    yield MagicMock()


def _created_users():
    created = []

    def create(_session, user):
        created.append(user)
        return user

    return created, create


def test_bootstrap_superadmin_creates_an_admin_user_for_the_local_idp():
    created, create = _created_users()

    with (
        patch.object(config, "IDP_PROVIDER", "local"),
        patch.object(config, "SUPERADMIN_EMAIL", "root@example.com"),
        patch.object(config, "SUPERADMIN_PASSWORD", "a-long-enough-password"),
        patch("codemie.clients.postgres.get_session", _session),
        patch("codemie.service.user.user_management_service.user_repository") as repository,
        patch("codemie.service.user.user_management_service.activity_event_repository"),
    ):
        repository.count_active_admins.return_value = 0
        repository.exists_by_email.return_value = False
        repository.exists_by_username.return_value = False
        repository.create.side_effect = create

        main._bootstrap_superadmin()

    assert len(created) == 1
    assert created[0].email == "root@example.com"
    assert created[0].is_admin is True
    assert created[0].auth_source == "local"


def test_bootstrap_superadmin_is_skipped_for_a_non_local_idp():
    with (
        patch.object(config, "IDP_PROVIDER", "keycloak"),
        patch.object(config, "SUPERADMIN_EMAIL", "root@example.com"),
        patch.object(config, "SUPERADMIN_PASSWORD", "a-long-enough-password"),
        patch("codemie.service.user.user_management_service.user_management_service") as service,
    ):
        main._bootstrap_superadmin()

    service.bootstrap_superadmin_startup.assert_not_called()


def test_bootstrap_superadmin_is_skipped_without_credentials():
    with (
        patch.object(config, "IDP_PROVIDER", "local"),
        patch.object(config, "SUPERADMIN_EMAIL", ""),
        patch.object(config, "SUPERADMIN_PASSWORD", ""),
        patch("codemie.service.user.user_management_service.user_management_service") as service,
    ):
        main._bootstrap_superadmin()

    service.bootstrap_superadmin_startup.assert_not_called()


def test_initialize_jwt_keys_loads_keys_for_the_local_idp():
    with (
        patch.object(config, "IDP_PROVIDER", "local"),
        patch("codemie.service.jwt_service.jwt_service") as jwt_service,
    ):
        main._initialize_jwt_keys()

    jwt_service.load_or_create_keys.assert_called_once()


def test_initialize_jwt_keys_is_skipped_for_a_non_local_idp():
    with (
        patch.object(config, "IDP_PROVIDER", "keycloak"),
        patch("codemie.service.jwt_service.jwt_service") as jwt_service,
    ):
        main._initialize_jwt_keys()

    jwt_service.load_or_create_keys.assert_not_called()
