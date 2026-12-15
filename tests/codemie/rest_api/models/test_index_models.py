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

import secrets

import pytest
from unittest.mock import MagicMock, patch
from fastapi import UploadFile
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from codemie.configs import config
from codemie.datasource.datasources_config import FILE_CONFIG, FileConfig
from codemie.rest_api.models.index import (
    RESPONSE_WITHHELD_FIELDS,
    IndexInfoProviderFields,
    IndexKnowledgeBaseFileTypes,
    IndexKnowledgeBaseFileRequest,
    IndexKnowledgeBaseRequest,
    IndexListItem,
    SharePointIndexInfo,
    UpdateKnowledgeBaseAzureDevOpsWikiRequest,
    UpdateKnowledgeBaseAzureDevOpsWorkItemRequest,
    UpdateKnowledgeBaseFileRequest,
    UpdateKnowledgeBaseGitFaqRequest,
    UpdateKnowledgeBaseGoogleRequest,
    UpdateKnowledgeBaseJiraRequest,
    UpdateKnowledgeBaseXWikiRequest,
    UpdateKnowledgeBaseXrayRequest,
)


class TestIndexKnowledgeBaseFileTypes:
    def test_values(self):
        result = IndexKnowledgeBaseFileTypes.values()
        assert result == [
            'pdf',
            'txt',
            'csv',
            'xml',
            'pptx',
            'docx',
            'xlsx',
            'xlsb',
            'html',
            'epub',
            'ipynb',
            'msg',
            'eml',
            'yaml',
            'yml',
            'json',
            'zip',
            'mp3',
            'jpg',
            'jpeg',
            'png',
            'gif',
            'vsdx',
        ]

    def test_file_config_excludes_mp4(self):
        assert ".mp4" in FILE_CONFIG.excluded_extensions

    def test_file_config_extras_default_to_empty_when_yaml_omits_excluded_extensions(self):
        assert FileConfig(chunk_size=1500, chunk_overlap=100).excluded_extensions == []

    def test_excluded_extensions_disjoint_from_allowed(self):
        normalised = {e.strip().lower().lstrip(".") for e in FILE_CONFIG.excluded_extensions}
        assert normalised.isdisjoint(set(IndexKnowledgeBaseFileTypes.values()))


def _mk_file(filename, size=1024):
    f = MagicMock(spec=UploadFile)
    f.size = size
    f.filename = filename
    return f


def _msg(names, exts):
    return f"Files with extension {exts} are not supported and cannot be indexed: {names}."


_BASE_ATTRS = {
    IndexKnowledgeBaseFileRequest: {
        'name': 'test_name',
        'project_name': 'test_project_name',
        'description': 'test_description',
        'project_space_visible': True,
        'user': None,
    },
    UpdateKnowledgeBaseFileRequest: {'name': 'test_name', 'project_name': 'test_project_name'},
}
_REQUESTS = [IndexKnowledgeBaseFileRequest, UpdateKnowledgeBaseFileRequest]


@pytest.mark.parametrize("request_cls", _REQUESTS)
class TestDisallowedExtensions:
    @pytest.mark.parametrize(
        "filename", ["clip.mp4", "CLIP.MP4", "a.b.mp4", "clip.mp4 ", " clip.mp4", " clip.mp4\t", "clip.mp4\n"]
    )
    def test_mp4_rejected(self, request_cls, filename):
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=[_mk_file(filename)])

        assert exc_info.value.errors()[0]["msg"] == _msg(filename, ".mp4")

    @pytest.mark.parametrize("filename", [".mp4", "clip.mp4.txt", None, ""])
    def test_not_mp4_accepted(self, request_cls, filename):
        assert request_cls(**_BASE_ATTRS[request_cls], files=[_mk_file(filename)])

    def test_mixed_lists_only_mp4_names(self, request_cls):
        files = [_mk_file("one.mp4"), _mk_file("doc.pdf"), _mk_file("two.mp4")]
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=files)

        assert exc_info.value.errors()[0]["msg"] == _msg("one.mp4, two.mp4", ".mp4")

    def test_distinct_extensions_listed_once(self, request_cls):
        files = [_mk_file("a.mp4"), _mk_file("b.MP4")]
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=files)

        assert exc_info.value.errors()[0]["msg"] == _msg("a.mp4, b.MP4", ".mp4")

    def test_oversize_mp4_yields_format_error_not_size_error(self, request_cls):
        big = _mk_file("clip.mp4", size=config.FILES_STORAGE_MAX_UPLOAD_SIZE + 1)
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=[big])

        assert exc_info.value.errors()[0]["msg"] == _msg("clip.mp4", ".mp4")

    def test_over_count_batch_with_mp4_yields_format_error_not_count_error(self, request_cls):
        files = [_mk_file(f"doc{i}.pdf") for i in range(config.FILE_DATASOURCE_MAX_UPLOAD_COUNT)] + [_mk_file("a.mp4")]
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=files)

        assert exc_info.value.errors()[0]["msg"] == _msg("a.mp4", ".mp4")

    def test_over_count_batch_of_permitted_files_still_yields_count_error(self, request_cls):
        files = [_mk_file(f"doc{i}.pdf") for i in range(config.FILE_DATASOURCE_MAX_UPLOAD_COUNT + 1)]
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=files)

        assert "Too many files" in exc_info.value.errors()[0]["msg"]

    def test_oversize_permitted_file_still_yields_size_error(self, request_cls):
        big = _mk_file("doc.pdf", size=config.FILES_STORAGE_MAX_UPLOAD_SIZE + 1)
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=[big])

        assert "File too large" in exc_info.value.errors()[0]["msg"]


@pytest.mark.parametrize("request_cls", _REQUESTS)
class TestConfigDrivenExclusion:
    def test_patched_excluded_extensions_changes_behaviour(self, request_cls, monkeypatch):
        monkeypatch.setattr(FILE_CONFIG, "excluded_extensions", [".PDF"])
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=[_mk_file("doc.pdf")])
        assert exc_info.value.errors()[0]["msg"] == _msg("doc.pdf", ".pdf")
        with pytest.raises(RequestValidationError) as mp4_exc:
            request_cls(**_BASE_ATTRS[request_cls], files=[_mk_file("clip.mp4")])
        assert mp4_exc.value.errors()[0]["msg"] == _msg("clip.mp4", ".mp4")

    @pytest.mark.parametrize("value", ["mp4", None, [], [".PDF"], ["avi"]])
    def test_mp4_is_rejected_whatever_the_configured_list_holds(self, request_cls, monkeypatch, value):
        monkeypatch.setattr(FILE_CONFIG, "excluded_extensions", value)
        with pytest.raises(RequestValidationError) as exc_info:
            request_cls(**_BASE_ATTRS[request_cls], files=[_mk_file("clip.mp4")])
        assert exc_info.value.errors()[0]["msg"] == _msg("clip.mp4", ".mp4")

    @pytest.mark.parametrize("value", ["mp4", None, []])
    def test_malformed_or_empty_blocks_nothing_beyond_the_baseline(self, request_cls, monkeypatch, value):
        monkeypatch.setattr(FILE_CONFIG, "excluded_extensions", value)
        assert request_cls(**_BASE_ATTRS[request_cls], files=[_mk_file("doc.pdf")])


class TestUpdateRequestDisallowedExtensions:
    def test_files_none_accepted(self):
        assert UpdateKnowledgeBaseFileRequest(**_BASE_ATTRS[UpdateKnowledgeBaseFileRequest], files=None)

    def test_uploaded_files_not_checked(self):
        request = UpdateKnowledgeBaseFileRequest(
            **_BASE_ATTRS[UpdateKnowledgeBaseFileRequest],
            uploaded_files='["old.mp4"]',
            files=[_mk_file("new.txt")],
        )
        assert request


class TestIndexKnowledgeBaseFileRequest:
    @pytest.fixture
    def mock_attrs(self):
        return {
            'name': 'test_name',
            'project_name': 'test_project_name',
            'description': 'test_description',
            'project_space_visible': True,
            'csv_separator': ',',
            'csv_start_row': 1,
            'csv_rows_per_document': 1,
            'user': None,
        }

    def test_validate_files_ok(self, mock_attrs):
        mock_file = MagicMock(spec=UploadFile)
        mock_file.size = 1024
        mock_file.filename = 'test_file.txt'

        assert IndexKnowledgeBaseFileRequest(**mock_attrs, files=[mock_file])

    def test_validate_files_count_low(self, mock_attrs):
        with pytest.raises(RequestValidationError):
            IndexKnowledgeBaseFileRequest(**mock_attrs, files=[])

    def test_validate_files_count_high(self, mock_attrs):
        mock_files = [_mk_file(f"test_file_{i}.txt") for i in range(11)]

        with pytest.raises(RequestValidationError):
            IndexKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

    def test_validate_files_count_respects_higher_configured_limit(self, mock_attrs, monkeypatch):
        monkeypatch.setattr(config, "FILE_DATASOURCE_MAX_UPLOAD_COUNT", 50)
        mock_files = [MagicMock(spec=UploadFile) for _ in range(20)]
        for f in mock_files:
            f.size = 1024
            f.filename = 'test_file.txt'

        assert IndexKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

    def test_validate_file_too_large(self, mock_attrs):
        mock_file = MagicMock(spec=UploadFile)
        mock_file.size = 1024 * 1024 * 1024 + 1
        mock_file.filename = 'test_file.jpg'

        with pytest.raises(RequestValidationError):
            IndexKnowledgeBaseFileRequest(**mock_attrs, files=[mock_file])

    @pytest.mark.parametrize("filename", ["photo.jpg", "photo.jpeg", "photo.png", "photo.gif", "photo.JPG"])
    def test_validate_image_too_large_raises(self, mock_attrs, filename):
        mock_file = MagicMock(spec=UploadFile)
        mock_file.size = 10 * 1024 * 1024 + 1
        mock_file.filename = filename

        with pytest.raises(RequestValidationError) as exc_info:
            IndexKnowledgeBaseFileRequest(**mock_attrs, files=[mock_file])

        assert "too large" in str(exc_info.value).lower()

    @pytest.mark.parametrize("filename", ["photo.jpg", "photo.jpeg", "photo.png", "photo.gif"])
    def test_validate_image_within_limit_ok(self, mock_attrs, filename):
        mock_file = MagicMock(spec=UploadFile)
        mock_file.size = 10 * 1024 * 1024
        mock_file.filename = filename

        assert IndexKnowledgeBaseFileRequest(**mock_attrs, files=[mock_file])

    def test_validate_non_image_above_image_limit_ok(self, mock_attrs):
        mock_file = MagicMock(spec=UploadFile)
        mock_file.size = 50 * 1024 * 1024
        mock_file.filename = 'document.pdf'

        assert IndexKnowledgeBaseFileRequest(**mock_attrs, files=[mock_file])

    def test_validate_image_error_message_contains_filename(self, mock_attrs):
        mock_file = MagicMock(spec=UploadFile)
        mock_file.size = 10 * 1024 * 1024 + 1
        mock_file.filename = 'my_photo.png'

        with pytest.raises(RequestValidationError) as exc_info:
            IndexKnowledgeBaseFileRequest(**mock_attrs, files=[mock_file])

        assert "my_photo.png" in str(exc_info.value)

    def test_validate_total_size_within_limit_ok(self, mock_attrs, monkeypatch):
        monkeypatch.setattr(config, "FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE", 2048)
        mock_files = [MagicMock(spec=UploadFile) for _ in range(2)]
        for f in mock_files:
            f.size = 1024
            f.filename = 'test_file.txt'

        assert IndexKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

    def test_validate_total_size_exceeded_raises(self, mock_attrs, monkeypatch):
        monkeypatch.setattr(config, "FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE", 2048)
        mock_files = [MagicMock(spec=UploadFile) for _ in range(3)]
        for f in mock_files:
            f.size = 1024
            f.filename = 'test_file.txt'

        with pytest.raises(RequestValidationError) as exc_info:
            IndexKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

        assert "total upload size" in str(exc_info.value).lower()


class TestUpdateKnowledgeBaseFileRequest:
    @pytest.fixture
    def mock_attrs(self):
        return {
            'name': 'test_name',
            'project_name': 'test_project_name',
        }

    def test_validate_files_count_at_default_limit_ok(self, mock_attrs):
        mock_files = [MagicMock(spec=UploadFile) for _ in range(10)]
        for f in mock_files:
            f.size = 1024
            f.filename = 'test_file.txt'

        assert UpdateKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

    def test_validate_files_count_above_default_limit_raises(self, mock_attrs):
        mock_files = [_mk_file(f"test_file_{i}.txt") for i in range(11)]

        with pytest.raises(RequestValidationError):
            UpdateKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

    def test_validate_files_count_respects_higher_configured_limit(self, mock_attrs, monkeypatch):
        monkeypatch.setattr(config, "FILE_DATASOURCE_MAX_UPLOAD_COUNT", 50)
        mock_files = [MagicMock(spec=UploadFile) for _ in range(20)]
        for f in mock_files:
            f.size = 1024
            f.filename = 'test_file.txt'

        assert UpdateKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

    def test_validate_total_size_within_limit_ok(self, mock_attrs, monkeypatch):
        monkeypatch.setattr(config, "FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE", 2048)
        mock_files = [MagicMock(spec=UploadFile) for _ in range(2)]
        for f in mock_files:
            f.size = 1024
            f.filename = 'test_file.txt'

        assert UpdateKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

    def test_validate_total_size_exceeded_raises(self, mock_attrs, monkeypatch):
        monkeypatch.setattr(config, "FILE_DATASOURCE_MAX_UPLOAD_TOTAL_SIZE", 2048)
        mock_files = [MagicMock(spec=UploadFile) for _ in range(3)]
        for f in mock_files:
            f.size = 1024
            f.filename = 'test_file.txt'

        with pytest.raises(RequestValidationError) as exc_info:
            UpdateKnowledgeBaseFileRequest(**mock_attrs, files=mock_files)

        assert "total upload size" in str(exc_info.value).lower()


class TestIndexKnowledgeBaseRequest:
    @pytest.fixture
    def valid_base_data(self):
        return {
            'project_name': 'codemie',
            'description': 'description goes here',
            'project_space_visible': True,
        }

    @pytest.mark.parametrize(
        "invalid_name",
        [
            '_test_name',
            '-test_name',
            'test@name',
            'test$name',
            'test name',
        ],
    )
    def test_invalid_names(self, valid_base_data, invalid_name):
        test_data = {**valid_base_data, 'name': invalid_name}
        with pytest.raises(ValidationError):
            IndexKnowledgeBaseRequest(**test_data)

    @pytest.mark.parametrize(
        "valid_name",
        [
            'test123',
            'Test123',
            'test-123',
            'test_123',
            'testName',
            'a123456',
        ],
    )
    def test_valid_names(self, valid_base_data, valid_name):
        test_data = {**valid_base_data, 'name': valid_name}
        try:
            IndexKnowledgeBaseRequest(**test_data)
        except ValidationError:
            pytest.fail(f"Validation failed for valid name '{valid_name}'")

    def test_name_min_length(self, valid_base_data):
        test_data = {**valid_base_data, 'name': 'tes'}
        with pytest.raises(ValidationError):
            IndexKnowledgeBaseRequest(**test_data)

    def test_name_max_length(self, valid_base_data):
        test_data = {**valid_base_data, 'name': 'a' * 51}
        with pytest.raises(ValidationError):
            IndexKnowledgeBaseRequest(**test_data)

    @pytest.mark.parametrize(
        "invalid_description",
        [
            "",
            "a" * 501,
        ],
    )
    def test_invalid_descriptions(self, invalid_description: str) -> None:
        with pytest.raises(ValidationError):
            IndexKnowledgeBaseRequest(
                name="test-kb", project_name="project1", description=invalid_description, project_space_visible=False
            )


@pytest.mark.parametrize(
    "request_cls, extra",
    [
        (UpdateKnowledgeBaseJiraRequest, {"jql": "project = X"}),
        (UpdateKnowledgeBaseXrayRequest, {"jql": "project = X"}),
        (UpdateKnowledgeBaseAzureDevOpsWikiRequest, {}),
        (UpdateKnowledgeBaseAzureDevOpsWorkItemRequest, {}),
        (UpdateKnowledgeBaseXWikiRequest, {}),
        (UpdateKnowledgeBaseGitFaqRequest, {}),
        (UpdateKnowledgeBaseGoogleRequest, {}),
    ],
)
class TestUpdateKnowledgeBaseEmbeddingModelField:
    def test_defaults_to_none(self, request_cls, extra):
        assert request_cls(name="n", project_name="p", **extra).embedding_model is None

    def test_accepts_value(self, request_cls, extra):
        assert request_cls(name="n", project_name="p", embedding_model="m", **extra).embedding_model == "m"


def _sharepoint_info() -> SharePointIndexInfo:
    return SharePointIndexInfo(
        site_url="https://t.sharepoint.com/sites/s",
        auth_type="oauth_codemie",
        oauth_client_id="c",
        access_token="tok",
        expires_at=123,
    )


class TestResponseWithheldFields:
    def test_withheld_map_strips_only_credential_keys(self):
        item = IndexListItem(
            id="1",
            project_name="p",
            repo_name="r",
            index_type="knowledge_base_sharepoint",
            sharepoint=_sharepoint_info(),
        )

        dumped = item.model_dump(exclude=RESPONSE_WITHHELD_FIELDS)

        for key in RESPONSE_WITHHELD_FIELDS["sharepoint"]:
            assert key not in dumped["sharepoint"]
        assert dumped["sharepoint"]["site_url"] == "https://t.sharepoint.com/sites/s"
        assert dumped["sharepoint"]["auth_type"] == "oauth_codemie"
        assert dumped["sharepoint"]["oauth_client_id"] == "c"
        assert "provider_fields" not in dumped

    def test_storage_dump_keeps_credential_fields(self):
        sharepoint = _sharepoint_info().model_dump()
        provider_fields = IndexInfoProviderFields(provider_id="p", toolkit_id="t", otp="x").model_dump()

        assert sharepoint["access_token"] == "tok"
        assert sharepoint["expires_at"] == 123
        assert provider_fields["otp"] == "x"


class TestOtpMatches:
    @pytest.mark.parametrize(
        ("stored", "received", "expected"),
        [
            (None, None, False),
            ("", None, False),
            ("", "", False),
            ("a", None, False),
            ("a", "", False),
            ("a", "b", False),
            ("a", "é", False),
            ("a", "a", True),
        ],
    )
    def test_otp_matches(self, stored, received, expected):
        assert IndexInfoProviderFields.otp_matches(stored, received) is expected

    def test_otp_matches_uses_constant_time_compare(self):
        with patch("codemie.rest_api.models.index.secrets.compare_digest", wraps=secrets.compare_digest) as compare:
            assert IndexInfoProviderFields.otp_matches("a", "a") is True

        compare.assert_called_once_with(b"a", b"a")


class TestSharePointReadOnly:
    def test_defaults_to_full_access_when_not_stored(self):
        from codemie.rest_api.models.index import SharePointIndexInfo

        info = SharePointIndexInfo.model_validate({"site_url": "https://t.sharepoint.com/sites/x"})
        assert info.read_only is False

    def test_update_fields_none_keeps_stored_value(self):
        from codemie.rest_api.models.index import IndexInfo, SharePointIndexInfo

        index = MagicMock(sharepoint=SharePointIndexInfo(site_url="https://t.sharepoint.com/sites/x", read_only=False))
        with patch("codemie.rest_api.models.index.flag_modified"):
            IndexInfo._update_sharepoint_fields(index, read_only=None)
        assert index.sharepoint.read_only is False

    def test_update_fields_changes_value(self):
        from codemie.rest_api.models.index import IndexInfo, SharePointIndexInfo

        index = MagicMock(sharepoint=SharePointIndexInfo(site_url="https://t.sharepoint.com/sites/x"))
        with patch("codemie.rest_api.models.index.flag_modified"):
            IndexInfo._update_sharepoint_fields(index, read_only=False)
        assert index.sharepoint.read_only is False

    def test_requests_default_read_only_to_none(self):
        from codemie.rest_api.models.index import (
            IndexKnowledgeBaseSharePointRequest,
            UpdateKnowledgeBaseSharePointRequest,
        )

        create = IndexKnowledgeBaseSharePointRequest(
            name="name-1", project_name="p", description="d", site_url="https://t.sharepoint.com/s"
        )
        update = UpdateKnowledgeBaseSharePointRequest(name="n", project_name="p")
        assert create.read_only is None
        assert update.read_only is None


class TestIndexListItemReadOnly:
    @staticmethod
    def _item(**sharepoint):
        from codemie.rest_api.models.index import IndexListItem, SharePointIndexInfo

        sp = (
            SharePointIndexInfo(site_url="https://t.sharepoint.com/sites/x", read_only=True, **sharepoint)
            if sharepoint
            else None
        )
        return IndexListItem(
            id="1", project_name="p", repo_name="r", index_type="knowledge_base_sharepoint", sharepoint=sp
        )

    def test_integration_auth_is_not_enforced(self):
        item = self._item(auth_type="integration", read_only_verified=True)
        assert item.read_only_enforced is False

    @pytest.mark.parametrize("auth_type", ["oauth_codemie", "oauth_custom"])
    def test_verified_oauth_is_enforced(self, auth_type):
        assert self._item(auth_type=auth_type, read_only_verified=True).read_only_enforced is True

    @pytest.mark.parametrize("auth_type", ["oauth_codemie", "oauth_custom"])
    def test_unverified_oauth_is_not_enforced(self, auth_type):
        assert self._item(auth_type=auth_type).read_only_enforced is False

    def test_read_write_is_never_enforced(self):
        from codemie.rest_api.models.index import IndexListItem, SharePointIndexInfo

        sp = SharePointIndexInfo(
            site_url="https://t.sharepoint.com/sites/x",
            auth_type="oauth_codemie",
            read_only=False,
            read_only_verified=True,
        )
        item = IndexListItem(id="1", project_name="p", repo_name="r", index_type="t", sharepoint=sp)
        assert item.read_only_enforced is False

    def test_row_stored_without_read_only_reports_full_access(self):
        from codemie.rest_api.models.index import IndexListItem, SharePointIndexInfo

        sp = SharePointIndexInfo.model_validate({"site_url": "https://t.sharepoint.com/sites/x"})
        item = IndexListItem(id="1", project_name="p", repo_name="r", index_type="t", sharepoint=sp)
        assert item.read_only is False

    def test_legacy_oauth_row_stays_unenforced_through_the_list_round_trip(self):
        """The list service re-wraps `model_dump()`, which materializes defaults; that must not read as verified."""
        from codemie.rest_api.models.index import IndexListItem, SharePointIndexInfo

        sp = SharePointIndexInfo.model_validate(
            {"site_url": "https://t.sharepoint.com/sites/x", "auth_type": "oauth_custom"}
        )
        item = IndexListItem(id="1", project_name="p", repo_name="r", index_type="t", sharepoint=sp)
        assert item.read_only is False
        assert item.read_only_enforced is False
        again = IndexListItem(**item.model_dump())
        assert again.read_only_enforced is False

    def test_non_sharepoint_item_has_no_read_only(self):
        from codemie.rest_api.models.index import IndexListItem

        item = IndexListItem(id="1", project_name="p", repo_name="r", index_type="t")
        assert item.read_only is None
        assert item.read_only_enforced is False


class TestReadOnlyVerifiedLifecycle:
    @staticmethod
    def _index(**sp):
        from codemie.rest_api.models.index import SharePointIndexInfo

        return MagicMock(
            sharepoint=SharePointIndexInfo(
                site_url="https://t.sharepoint.com/sites/x",
                auth_type="oauth_codemie",
                read_only_verified=True,
                **{"read_only": True, **sp},
            )
        )

    def _update(self, index, **kwargs):
        from codemie.rest_api.models.index import IndexInfo

        # A MagicMock index would stub the helper too; bind the real one
        index._clear_read_only_verification = lambda *a: IndexInfo._clear_read_only_verification(index, *a)
        with patch("codemie.rest_api.models.index.flag_modified"):
            IndexInfo._update_sharepoint_fields(index, **kwargs)

    def test_unrelated_update_keeps_verification(self):
        index = self._index()
        self._update(index, site_url="https://t.sharepoint.com/sites/y", read_only=True, auth_type="oauth_codemie")
        assert index.sharepoint.read_only_verified is True

    def test_changing_auth_type_clears_verification(self):
        index = self._index()
        self._update(index, auth_type="oauth_custom")
        assert index.sharepoint.read_only_verified is False

    def test_changing_read_only_clears_verification(self):
        index = self._index()
        self._update(index, read_only=False)
        assert index.sharepoint.read_only_verified is False

    def test_defaults_to_unverified(self):
        from codemie.rest_api.models.index import SharePointIndexInfo

        assert SharePointIndexInfo(site_url="https://t.sharepoint.com/sites/x").read_only_verified is False
