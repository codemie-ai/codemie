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


"""Read-only binding of SharePoint data sources: token scope check on create and update."""

import base64
import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi import BackgroundTasks, status

from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.index import IndexKnowledgeBaseSharePointRequest
from codemie.rest_api.routers.index import kb_sharepoint
from codemie.rest_api.routers.index._common import validate_sharepoint_token_scope

MODULE = "codemie.rest_api.routers.index.kb_sharepoint"


def _jwt(claims: dict) -> str:
    def enc(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


WRITE_TOKEN = _jwt({"exp": 4102444800, "scp": "Sites.ReadWrite.All Files.Read.All User.Read"})
READ_TOKEN = _jwt({"exp": 4102444800, "scp": "Sites.Read.All Files.Read.All User.Read"})


def _scope_error_code(token: str, *, read_only: bool) -> int | None:
    """Return the error code the scope check raises for this token, or None when it accepts the token."""
    try:
        validate_sharepoint_token_scope(token, read_only=read_only)
    except ExtendedHTTPException as exc:
        return exc.code
    return None


class TestValidateSharepointTokenScope:
    def test_read_only_rejects_write_scope(self):
        with pytest.raises(ExtendedHTTPException) as exc:
            validate_sharepoint_token_scope(WRITE_TOKEN, read_only=True)
        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_read_only_accepts_read_scope(self):
        assert _scope_error_code(READ_TOKEN, read_only=True) is None

    def test_not_read_only_accepts_write_scope(self):
        assert _scope_error_code(WRITE_TOKEN, read_only=False) is None

    @pytest.mark.parametrize("token", ["not-a-jwt", "a.b.c", _jwt({"exp": 1})])
    def test_unverifiable_token_is_rejected_when_read_only(self, token):
        with pytest.raises(ExtendedHTTPException) as exc:
            validate_sharepoint_token_scope(token, read_only=True)
        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY

    @pytest.mark.parametrize("token", ["not-a-jwt", _jwt({"exp": 1})])
    def test_unverifiable_token_is_accepted_when_not_read_only(self, token):
        assert _scope_error_code(token, read_only=False) is None

    @pytest.mark.parametrize("scope", ["Sites.Manage.All", "Sites.FullControl.All", "sites.readwrite.all"])
    def test_read_only_rejects_manage_and_full_control_scopes(self, scope):
        with pytest.raises(ExtendedHTTPException) as exc:
            validate_sharepoint_token_scope(_jwt({"scp": f"Sites.Read.All {scope}"}), read_only=True)
        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_read_only_rejects_write_app_role(self):
        with pytest.raises(ExtendedHTTPException):
            validate_sharepoint_token_scope(_jwt({"roles": ["Sites.ReadWrite.All"]}), read_only=True)

    def test_read_only_accepts_read_app_role(self):
        assert _scope_error_code(_jwt({"roles": ["Sites.Read.All"]}), read_only=True) is None


def _create_request(**overrides) -> IndexKnowledgeBaseSharePointRequest:
    data = {
        "name": "sp-index",
        "project_name": "proj",
        "description": "d",
        "site_url": "https://t.sharepoint.com/sites/x",
        "auth_type": "oauth_custom",
        "access_token": WRITE_TOKEN,
    }
    data.update(overrides)
    return IndexKnowledgeBaseSharePointRequest(**data)


def _call_create(request):
    raw_request = MagicMock()
    raw_request.state.user = MagicMock(id="u1")
    with (
        patch(f"{MODULE}._index_unique_check"),
        patch(f"{MODULE}._kb_demo_user_check"),
        patch(f"{MODULE}.SharePointDatasourceProcessor") as processor,
    ):
        response = kb_sharepoint.index_knowledge_base_sharepoint(request, raw_request, BackgroundTasks())
    return response, processor


class TestCreateReadOnly:
    def test_omitted_read_only_creates_full_access(self):
        _, processor = _call_create(_create_request())
        sp_config = processor.call_args.kwargs["sp_config"]
        assert sp_config.read_only is False
        assert sp_config.read_only_verified is False

    def test_explicit_read_only_rejects_write_token(self):
        with pytest.raises(ExtendedHTTPException) as exc:
            _call_create(_create_request(read_only=True))
        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_omitted_read_only_with_unreadable_token_creates_full_access(self):
        _, processor = _call_create(_create_request(access_token="not-a-jwt"))
        assert processor.call_args.kwargs["sp_config"].read_only is False

    def test_read_only_false_accepts_write_token(self):
        _, processor = _call_create(_create_request(read_only=False))
        assert processor.call_args.kwargs["sp_config"].read_only is False

    def test_explicit_read_only_true_passed_to_processor(self):
        _, processor = _call_create(_create_request(read_only=True, access_token=READ_TOKEN))
        assert processor.call_args.kwargs["sp_config"].read_only is True

    def test_integration_auth_skips_scope_check(self):
        with patch(f"{MODULE}.SettingsService.get_sharepoint_creds"):
            _, processor = _call_create(_create_request(auth_type="integration", access_token=None))
        assert processor.call_args.kwargs["sp_config"].read_only is False

    def test_read_only_oauth_create_is_verified(self):
        """The token passed validate_sharepoint_token_scope before the processor was built."""
        _, processor = _call_create(_create_request(read_only=True, access_token=READ_TOKEN))
        assert processor.call_args.kwargs["sp_config"].read_only_verified is True

    def test_read_write_oauth_create_is_not_verified(self):
        _, processor = _call_create(_create_request(read_only=False))
        assert processor.call_args.kwargs["sp_config"].read_only_verified is False

    def test_integration_create_is_not_verified(self):
        with patch(f"{MODULE}.SettingsService.get_sharepoint_creds"):
            _, processor = _call_create(_create_request(auth_type="integration", access_token=None))
        assert processor.call_args.kwargs["sp_config"].read_only_verified is False


# ---------------------------------------------------------------------------
# Update route: authorization and read-only reconciliation
# ---------------------------------------------------------------------------

from codemie.rest_api.models.index import SharePointIndexInfo, UpdateKnowledgeBaseSharePointRequest  # noqa: E402


def _kb_index(*, owner=False, manager=False, read_only=True, auth_type="oauth_custom", verified=False):
    index = MagicMock()
    index.project_name = "proj"
    index.project_space_visible = True
    index.setting_id = None
    index.description = "d"
    index.sharepoint = SharePointIndexInfo(
        site_url="https://t.sharepoint.com/sites/x",
        read_only=read_only,
        auth_type=auth_type,
        read_only_verified=verified,
    )
    index.is_owned_by.return_value = owner
    index.is_managed_by.return_value = manager
    return index


def _user(is_admin=False):
    user = MagicMock(id="u1", is_admin=is_admin)
    return user


def _call_update(kb_index, *, user=None, can_write=True, full_reindex=False, **fields):
    request = UpdateKnowledgeBaseSharePointRequest(name="sp-index", project_name="proj", **fields)
    raw_request = MagicMock()
    raw_request.state.user = user or _user()
    ability = MagicMock()
    ability.return_value.can.return_value = can_write
    with (
        patch(f"{MODULE}.KnowledgeBaseIndexInfo.filter_by_project_and_repo", return_value=[kb_index]),
        patch(f"{MODULE}.Ability", ability),
        patch(f"{MODULE}._validate_project_change"),
        patch(f"{MODULE}.SharePointDatasourceProcessor") as processor,
    ):
        response = kb_sharepoint.update_knowledge_base_sharepoint(
            request, raw_request, BackgroundTasks(), full_reindex=full_reindex
        )
    return response, processor


def _update_error_code(kb_index, **kwargs) -> int:
    """Run the update expecting it to be refused; return the error code. The index must stay untouched."""
    with pytest.raises(ExtendedHTTPException) as exc:
        _call_update(kb_index, **kwargs)
    kb_index.update_index.assert_not_called()
    return exc.value.code


class TestUpdateAuthorization:
    def test_outsider_is_forbidden(self):
        assert _update_error_code(_kb_index(), can_write=False, description="x") == status.HTTP_403_FORBIDDEN

    def test_member_resending_unchanged_values_is_allowed(self):
        kb_index = _kb_index()
        _call_update(kb_index, project_space_visible=True, new_project_name="proj", read_only=True, description="x")
        kb_index.update_index.assert_called_once()

    def test_member_cannot_flip_project_space_visible(self):
        assert _update_error_code(_kb_index(), project_space_visible=False) == status.HTTP_403_FORBIDDEN

    def test_member_cannot_move_project(self):
        assert _update_error_code(_kb_index(), new_project_name="other") == status.HTTP_403_FORBIDDEN

    def test_member_cannot_flip_read_only(self):
        assert _update_error_code(_kb_index(), read_only=False, access_token=WRITE_TOKEN) == status.HTTP_403_FORBIDDEN

    @pytest.mark.parametrize(
        "kb_index,user",
        [
            (_kb_index(owner=True), _user()),
            (_kb_index(manager=True), _user()),
            (_kb_index(), _user(is_admin=True)),
        ],
        ids=["owner", "project_admin", "platform_admin"],
    )
    def test_privileged_roles_can_flip_sharing(self, kb_index, user):
        _call_update(kb_index, user=user, project_space_visible=False)
        assert kb_index.update_index.call_args.kwargs["project_space_visible"] is False


class TestUpdateReadOnlyReconciliation:
    def test_omitted_read_only_keeps_stored_value(self):
        kb_index = _kb_index(owner=True, read_only=False)
        _call_update(kb_index, description="x")
        assert kb_index.update_index.call_args.kwargs["read_only"] is None

    def test_write_token_with_verified_read_only_is_rejected(self):
        kb_index = _kb_index(owner=True, read_only=True, verified=True)
        with pytest.raises(ExtendedHTTPException) as exc:
            _call_update(kb_index, access_token=WRITE_TOKEN)
        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
        kb_index.update_index.assert_not_called()

    def test_row_stored_without_a_mode_accepts_write_token(self):
        """A source created before the flag existed has full access, exactly as before."""
        kb_index = _kb_index(owner=True)
        kb_index.sharepoint = SharePointIndexInfo.model_validate(
            {"site_url": "https://t.sharepoint.com/sites/x", "auth_type": "oauth_custom"}
        )
        _call_update(kb_index, access_token=WRITE_TOKEN)
        kb_index.update_index.assert_called_once()

    def test_write_token_allowed_when_flag_is_off(self):
        kb_index = _kb_index(owner=True, read_only=False)
        _call_update(kb_index, access_token=WRITE_TOKEN)
        kb_index.update_index.assert_called_once()

    def test_flipping_read_only_without_token_on_oauth_is_rejected(self):
        kb_index = _kb_index(owner=True, read_only=True)
        with pytest.raises(ExtendedHTTPException) as exc:
            _call_update(kb_index, read_only=False)
        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
        kb_index.update_index.assert_not_called()

    def test_flipping_read_only_on_oauth_needs_a_reindex(self):
        """A plain save validates the token but never stores it, so the mode change must go through Save & Reindex."""
        kb_index = _kb_index(owner=True, read_only=False, verified=False)
        with pytest.raises(ExtendedHTTPException) as exc:
            _call_update(kb_index, read_only=True, access_token=READ_TOKEN)
        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert "Save & Reindex" in exc.value.details
        kb_index.update_index.assert_not_called()

    def test_flipping_read_only_on_oauth_with_reindex_is_verified(self):
        kb_index = _kb_index(owner=True, read_only=False, verified=False)
        _, processor = _call_update(kb_index, full_reindex=True, read_only=True, access_token=READ_TOKEN)
        sp_config = processor.call_args.kwargs["sp_config"]
        assert sp_config.read_only is True
        assert sp_config.read_only_verified is True

    def test_flipping_read_only_with_integration_auth_needs_no_token(self):
        kb_index = _kb_index(owner=True, read_only=True, auth_type="integration")
        _call_update(kb_index, read_only=False)
        assert kb_index.update_index.call_args.kwargs["read_only"] is False

    def test_reindex_rejects_write_token_for_read_only_source(self):
        kb_index = _kb_index(owner=True, read_only=True, verified=True)
        with pytest.raises(ExtendedHTTPException) as exc:
            _call_update(kb_index, full_reindex=True, access_token=WRITE_TOKEN)
        assert exc.value.code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_reindex_scope_failure_persists_nothing(self):
        kb_index = _kb_index(owner=True, read_only=True)
        with pytest.raises(ExtendedHTTPException):
            _call_update(kb_index, full_reindex=True, auth_type="oauth_custom", access_token=None, description="x")
        kb_index.update_index.assert_not_called()

    def test_reindex_passes_stored_read_only_to_processor(self):
        kb_index = _kb_index(owner=True, read_only=True)
        _, processor = _call_update(kb_index, full_reindex=True, access_token=READ_TOKEN)
        assert processor.call_args.kwargs["sp_config"].read_only is True

    def test_reindex_with_a_checked_read_token_is_verified(self):
        kb_index = _kb_index(owner=True, read_only=True)
        _, processor = _call_update(kb_index, full_reindex=True, access_token=READ_TOKEN)
        assert processor.call_args.kwargs["sp_config"].read_only_verified is True

    def test_reindex_of_a_read_write_source_is_not_verified(self):
        kb_index = _kb_index(owner=True, read_only=False)
        _, processor = _call_update(kb_index, full_reindex=True, access_token=WRITE_TOKEN)
        assert processor.call_args.kwargs["sp_config"].read_only_verified is False

    def test_reindex_of_an_integration_source_is_not_verified(self):
        kb_index = _kb_index(owner=True, read_only=True, auth_type="integration")
        with patch(f"{MODULE}.SettingsService.get_sharepoint_creds"):
            _, processor = _call_update(kb_index, full_reindex=True)
        assert processor.call_args.kwargs["sp_config"].read_only_verified is False
