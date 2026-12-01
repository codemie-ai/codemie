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

import pytest
from unittest.mock import AsyncMock, MagicMock
from fastapi import Request
from codemie.rest_api.security.idp.local import LocalIdp, USER_ID_HEADER
from codemie.rest_api.security.user import User


def _make_request(user_id: str) -> Request:
    headers = {USER_ID_HEADER: user_id}
    return Request(
        scope={"type": "http", "method": "GET", "headers": [[k.encode(), v.encode()] for k, v in headers.items()]}
    )


@pytest.fixture
def local_idp():
    return LocalIdp()


def test_get_session_cookie(local_idp):
    """Test that get_session_cookie returns empty string"""
    assert local_idp.get_session_cookie() == ""


@pytest.mark.asyncio
async def test_authenticate_with_header(mocker):
    """Test authentication with user-id header"""
    mocker.patch("codemie.rest_api.security.idp.local.config.ENV", "local")
    idp = LocalIdp()
    test_user_id = "test_user"

    user = await idp.authenticate(_make_request(test_user_id))
    assert isinstance(user, User)
    assert user.id == test_user_id
    assert user.username == test_user_id
    assert user.name == test_user_id


@pytest.mark.asyncio
async def test_authenticate_with_explicit_user_id(mocker):
    """Test authentication with explicitly provided user_id"""
    mocker.patch("codemie.rest_api.security.idp.local.config.ENV", "local")
    idp = LocalIdp()
    test_user_id = "explicit_user"

    user = await idp.authenticate(_make_request(test_user_id))
    assert isinstance(user, User)
    assert user.id == test_user_id
    assert user.username == test_user_id
    assert user.name == test_user_id


@pytest.mark.asyncio
async def test_authenticate_db_success_preserves_db_is_admin(mocker):
    """Authentication keeps the is_admin flag stored on the user row."""
    mocker.patch("codemie.rest_api.security.idp.local.config.ENV", "dev")

    idp = LocalIdp()
    test_user_id = "db_user"

    mock_project = MagicMock(project_name="proj-1", is_project_admin=True)
    mock_kb = MagicMock(kb_name="kb-1")
    mock_db_user = MagicMock()
    mock_db_user.id = test_user_id
    mock_db_user.username = "db_username"
    mock_db_user.name = "DB Name"
    mock_db_user.email = "db@example.com"
    mock_db_user.picture = "http://pic"
    mock_db_user.user_type = None
    mock_db_user.is_admin = True
    mock_db_user.is_maintainer = False
    mock_db_user.is_auditor = False
    mock_db_user.project_limit = 10

    class _AsyncSessionCtx:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *_):
            pass

    mocker.patch("codemie.clients.postgres.get_async_session", return_value=_AsyncSessionCtx())
    mocker.patch(
        "codemie.repository.user_repository.user_repository.aget_active_by_id",
        new=AsyncMock(return_value=mock_db_user),
    )
    mocker.patch(
        "codemie.repository.user_project_repository.user_project_repository.aget_by_user_id",
        new=AsyncMock(return_value=[mock_project]),
    )
    mocker.patch(
        "codemie.repository.user_kb_repository.user_kb_repository.aget_by_user_id",
        new=AsyncMock(return_value=[mock_kb]),
    )

    user = await idp.authenticate(_make_request(test_user_id))

    assert user.id == test_user_id
    assert user.username == "db_username"
    assert user.name == "DB Name"
    assert user.email == "db@example.com"
    assert user.is_admin is True
    assert user.project_names == ["proj-1"]
    assert user.admin_project_names == ["proj-1"]
    assert user.knowledge_bases == ["kb-1"]


@pytest.mark.asyncio
async def test_authenticate_db_success_populates_default_project(mocker):
    """default_project is derived from the UserProject row with is_default=True."""
    mocker.patch("codemie.rest_api.security.idp.local.config.ENV", "not-local")

    idp = LocalIdp()
    test_user_id = "db_user"

    mock_project = MagicMock(project_name="proj-1", is_project_admin=True, is_default=True)
    mock_kb = MagicMock(kb_name="kb-1")
    mock_db_user = MagicMock()
    mock_db_user.id = test_user_id
    mock_db_user.username = "db_username"
    mock_db_user.name = "DB Name"
    mock_db_user.email = "db@example.com"
    mock_db_user.picture = "http://pic"
    mock_db_user.user_type = None
    mock_db_user.is_admin = True
    mock_db_user.is_maintainer = False
    mock_db_user.is_auditor = False
    mock_db_user.project_limit = 10

    class _AsyncSessionCtx:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *_):
            pass

    mocker.patch("codemie.clients.postgres.get_async_session", return_value=_AsyncSessionCtx())
    mocker.patch(
        "codemie.repository.user_repository.user_repository.aget_active_by_id",
        new=AsyncMock(return_value=mock_db_user),
    )
    mocker.patch(
        "codemie.repository.user_project_repository.user_project_repository.aget_by_user_id",
        new=AsyncMock(return_value=[mock_project]),
    )
    mocker.patch(
        "codemie.repository.user_kb_repository.user_kb_repository.aget_by_user_id",
        new=AsyncMock(return_value=[mock_kb]),
    )

    user = await idp.authenticate(_make_request(test_user_id))

    assert user.default_project == "proj-1"


@pytest.mark.asyncio
async def test_authenticate_refuses_when_the_lookup_fails(mocker):
    from codemie.core.exceptions import ExtendedHTTPException

    mocker.patch("codemie.rest_api.security.idp.local.config.ENV", "dev")
    mocker.patch("codemie.clients.postgres.get_async_session", side_effect=RuntimeError("db down"))

    with pytest.raises(ExtendedHTTPException) as exc_info:
        await LocalIdp().authenticate(_make_request("some_user"))

    assert exc_info.value.code == 401


class _EmptyAsyncSession:
    async def __aenter__(self):
        return MagicMock()

    async def __aexit__(self, *_):
        pass


def _patch_owner_lookup(mocker, *, active, existing):
    mocker.patch("codemie.rest_api.security.idp.local.config.ENV", "dev")
    mocker.patch("codemie.clients.postgres.get_async_session", return_value=_EmptyAsyncSession())
    mocker.patch(
        "codemie.repository.user_repository.user_repository.aget_active_by_id",
        new=AsyncMock(return_value=active),
    )
    mocker.patch(
        "codemie.repository.user_repository.user_repository.aget_by_id",
        new=AsyncMock(return_value=existing),
    )


@pytest.mark.asyncio
async def test_authenticate_refuses_deactivated_user(mocker):
    """A deactivated user gets 401, also on the signed trigger callback path (EPMCDME-13928)."""
    from codemie.core.exceptions import ExtendedHTTPException

    _patch_owner_lookup(mocker, active=None, existing=MagicMock())

    with pytest.raises(ExtendedHTTPException) as exc_info:
        await LocalIdp().authenticate(_make_request("deactivated_user"))

    assert exc_info.value.code == 401
    assert exc_info.value.details == "User is not active"


@pytest.mark.asyncio
async def test_authenticate_refuses_user_missing_from_db(mocker):
    """A user with no users row gets no stand-in outside ENV local, signed callbacks included (EPMCDME-13928)."""
    from codemie.core.exceptions import ExtendedHTTPException

    _patch_owner_lookup(mocker, active=None, existing=None)

    with pytest.raises(ExtendedHTTPException) as exc_info:
        await LocalIdp().authenticate(_make_request("legacy_user"))

    assert exc_info.value.code == 401
    assert exc_info.value.details == "User is not active"


@pytest.mark.asyncio
async def test_authenticate_keeps_stand_in_on_local(mocker):
    mocker.patch("codemie.rest_api.security.idp.local.config.ENV", "local")

    user = await LocalIdp().authenticate(_make_request("local_user"))

    assert user.id == "local_user"


@pytest.mark.asyncio
async def test_the_user_is_loaded_by_id_alone(mocker):
    mocker.patch("codemie.rest_api.security.idp.local.config.ENV", "dev")
    mocker.patch("codemie.clients.postgres.get_async_session", return_value=_EmptyAsyncSession())
    lookup = mocker.patch(
        "codemie.service.user.user_by_id_loader.aload_user_by_id",
        new=AsyncMock(return_value=MagicMock(user=User(id="owner-1", username="owner-1"), has_row=True)),
    )

    await LocalIdp().authenticate(_make_request("owner-1"))

    assert lookup.await_args.args[1] == "owner-1"
    assert lookup.await_args.kwargs == {}
