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

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

import pytest
from fastapi import Request, status

from codemie.clients.postgres import get_session
from codemie.configs import config
from codemie.configs.customer_config import customer_config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.main import app
from codemie.rest_api.security import jwt_local
from codemie.rest_api.security.authentication import authenticate, sign_internal_request
from codemie.rest_api.security.idp.factory import IdpFactory
from codemie.rest_api.security.teams_authentication_resolver import TEAMS_SENDER_EMAIL_HEADER
from codemie.rest_api.security.user import User
from codemie.service.settings.settings_request_validator import TEAMS_BOT_INTEGRATION_FEATURE
from codemie.service.user.user_by_id_loader import load_user_by_id
from codemie_acs.testing import authenticate_as
from tests.codemie_acs.seed import SeedUser

_ISSUED_TOKENS: dict[str, str] = {}
EXTERNAL_IDP_PROVIDER = "acs-external"
CLIENT_TOKEN_HEADER = "X-Acs-Client-Token"


def load_user(seed_user: SeedUser) -> User:
    with get_session() as session:
        user = load_user_by_id(session, seed_user.id).user
    if user is None:
        raise LookupError(f"no active user {seed_user.key}")
    return user


@contextmanager
def as_user(user: User) -> Iterator[User]:
    previous = app.dependency_overrides.get(authenticate)
    app.dependency_overrides[authenticate] = authenticate_as(user)
    try:
        yield user
    finally:
        if previous is None:
            app.dependency_overrides.pop(authenticate, None)
        else:
            app.dependency_overrides[authenticate] = previous


def _validate_issued_token(token: str) -> dict[str, str]:
    user_id = _ISSUED_TOKENS.get(token)
    if user_id is None:
        raise ExtendedHTTPException(code=status.HTTP_401_UNAUTHORIZED, message="Invalid token")
    return {"sub": user_id}


def idp_headers(monkeypatch: pytest.MonkeyPatch, user: SeedUser) -> dict[str, str]:
    token = f"acs-idp-{user.id}-{uuid4()}"
    monkeypatch.setattr(config, "IDP_PROVIDER", "local")
    monkeypatch.setattr(config, "JWKS_VALIDATION_ENABLED", False)
    monkeypatch.setitem(_ISSUED_TOKENS, token, user.id)
    monkeypatch.setattr(jwt_local, "validate_local_jwt", _validate_issued_token)
    return {"Authorization": f"Bearer {token}"}


def teams_headers(monkeypatch: pytest.MonkeyPatch, bot: SeedUser, sender: SeedUser) -> dict[str, str]:
    config_class = type(customer_config)
    enabled = config_class.is_feature_enabled

    def is_feature_enabled(self, feature_key: str) -> bool:
        return feature_key == TEAMS_BOT_INTEGRATION_FEATURE or enabled(self, feature_key)

    monkeypatch.setattr(config, "TEAMS_SERVICE_ACCOUNT_ID", bot.id)
    monkeypatch.setattr(config_class, "is_feature_enabled", is_feature_enabled)
    return {**idp_headers(monkeypatch, bot), TEAMS_SENDER_EMAIL_HEADER: sender.email}


def signed_headers(user: SeedUser) -> dict[str, str]:
    return sign_internal_request(user.id)


class _ExternalIdp:
    def __init__(self, user: User) -> None:
        self._user = user

    async def authenticate(self, request: Request) -> User:
        authorization = request.headers.get("Authorization", "")
        return self._user.model_copy(
            deep=True,
            update={
                "auth_token": authorization.removeprefix("Bearer "),
                "client_access_token": request.headers.get(CLIENT_TOKEN_HEADER),
            },
        )


def _external_login(monkeypatch: pytest.MonkeyPatch, user: SeedUser, *, user_token: bool, client_token: bool):
    idp = _ExternalIdp(load_user(user))
    monkeypatch.setattr(config, "IDP_PROVIDER", EXTERNAL_IDP_PROVIDER)
    monkeypatch.setattr(config, "JWKS_VALIDATION_ENABLED", False)
    monkeypatch.setattr(IdpFactory, "create", lambda provider_type=None: idp)
    headers: dict[str, str] = {}
    if user_token:
        headers["Authorization"] = f"Bearer acs-user-token-{user.id}-{uuid4()}"
    if client_token:
        headers[CLIENT_TOKEN_HEADER] = f"acs-client-token-{user.id}-{uuid4()}"
    return headers


def external_idp_headers(monkeypatch: pytest.MonkeyPatch, user: SeedUser) -> dict[str, str]:
    return _external_login(monkeypatch, user, user_token=True, client_token=False)


def bff_headers(monkeypatch: pytest.MonkeyPatch, user: SeedUser) -> dict[str, str]:
    return _external_login(monkeypatch, user, user_token=False, client_token=True)


def both_tokens_headers(monkeypatch: pytest.MonkeyPatch, user: SeedUser) -> dict[str, str]:
    return _external_login(monkeypatch, user, user_token=True, client_token=True)
