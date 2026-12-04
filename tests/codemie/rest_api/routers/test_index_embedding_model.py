# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an “AS IS” BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""embedding_model on datasource PUT requests: a changed model is accepted only with a full reindex that runs.

To cover another datasource type, append one Case row to CASES.
"""

from contextlib import ExitStack
from dataclasses import dataclass, field
from unittest.mock import MagicMock, patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient

from codemie.rest_api.security.authentication import authenticate
from codemie.rest_api.security.user import User
from tests.codemie.rest_api.routers.test_index import app

COMMON = "codemie.rest_api.routers.index._common"
STORED_MODEL = "stored-model"
DEFAULT_MODEL = "default-model"
NEW_MODEL = "new-model"
REJECTION_MESSAGE = "Changing the embedding model requires a full reindex"


@dataclass(frozen=True)
class Case:
    type: str
    url: str
    prefix: str  # module of the endpoint: where filter_by_project_and_repo and the processor are looked up
    body: dict
    extra_patches: tuple = ()  # names in `prefix` to replace with MagicMock (creds, processor)
    supports_incremental: bool = False
    flags: dict = field(default_factory=dict)  # query flags besides full_reindex
    gated: bool = False  # update_index runs only when something changed: omitted/empty model means no call at all


_ATLASSIAN = "codemie.rest_api.routers.index.kb_atlassian"
_ADO = "codemie.rest_api.routers.index.kb_azure_devops"
_XWIKI = "codemie.rest_api.routers.index.kb_xwiki"
_GIT_FAQ = "codemie.rest_api.routers.index.kb_git_faq"
_GOOGLE = "codemie.rest_api.routers.index.kb_google"

CASES = [
    Case(
        type="jira",
        url="/v1/index/knowledge_base/jira",
        prefix=_ATLASSIAN,
        body={"name": "idx", "project_name": "proj", "jql": "project=TEST"},
        extra_patches=("SettingsService.get_jira_creds", "JiraDatasourceProcessor"),
        supports_incremental=True,
    ),
    Case(
        type="xray",
        url="/v1/index/knowledge_base/xray",
        prefix=_ATLASSIAN,
        body={"name": "idx", "project_name": "proj", "jql": "project=TEST"},
        extra_patches=("SettingsService.get_xray_creds", "XrayDatasourceProcessor"),
        supports_incremental=True,
    ),
    Case(
        type="azure_devops_wiki",
        url="/v1/index/knowledge_base/azure_devops_wiki",
        prefix=_ADO,
        body={"name": "idx", "project_name": "proj", "wiki_query": "q"},
        extra_patches=("SettingsService.get_azure_devops_creds", "AzureDevOpsWikiDatasourceProcessor"),
        supports_incremental=True,
    ),
    Case(
        type="azure_devops_work_item",
        url="/v1/index/knowledge_base/azure_devops_work_item",
        prefix=_ADO,
        body={"name": "idx", "project_name": "proj", "wiql_query": "q"},
        extra_patches=("SettingsService.get_azure_devops_creds", "AzureDevOpsWorkItemDatasourceProcessor"),
        supports_incremental=True,
    ),
    Case(
        type="xwiki",
        url="/v1/index/knowledge_base/xwiki",
        prefix=_XWIKI,
        body={"name": "idx", "project_name": "proj", "space": "S"},
        extra_patches=("SettingsService.get_xwiki_creds", "XWikiDatasourceProcessor"),
    ),
    Case(
        type="git_faq",
        url="/v1/index/knowledge_base/git_faq",
        prefix=_GIT_FAQ,
        body={"name": "idx", "project_name": "proj"},
        extra_patches=("GitFaqDatasourceProcessor",),
        gated=True,
    ),
    Case(
        type="google",
        url="/v1/index/knowledge_base/google",
        prefix=_GOOGLE,
        body={"name": "idx", "project_name": "proj"},
        extra_patches=("GoogleDocDatasourceProcessor",),
        gated=True,
    ),
]

INCREMENTAL_CASES = [(c, flags) for c in CASES if c.supports_incremental for flags in ("incremental", "both")]


@pytest.fixture
def auth_headers():
    user = User(id="test_user", username="test_user", name="test_user")

    def mock_authenticate(request: Request = None):
        if request:
            request.state.user = user
        return user

    app.dependency_overrides[authenticate] = mock_authenticate
    yield {"user-id": user.id}
    app.dependency_overrides = {}


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def kb_index():
    index = MagicMock()
    index.embeddings_model = STORED_MODEL
    index.setting_id = None
    index.project_space_visible = True
    return index


def _put(client, case, auth_headers, kb_index, *, model, query="", stored="unchanged", mocks=None):
    """PUT with the datasource looked up as `kb_index`; the default embedding model is DEFAULT_MODEL."""
    if stored != "unchanged":
        kb_index.embeddings_model = stored
    body = dict(case.body)
    if model != "omit":
        body["embedding_model"] = model
    with ExitStack() as stack:
        stack.enter_context(
            patch(f"{case.prefix}.KnowledgeBaseIndexInfo.filter_by_project_and_repo", return_value=[kb_index])
        )
        stack.enter_context(patch(f"{COMMON}.llm_service", MagicMock(default_embedding_model=DEFAULT_MODEL)))
        for name in case.extra_patches:
            m = stack.enter_context(patch(f"{case.prefix}.{name}"))
            if mocks is not None:
                mocks[name] = m
        return client.put(f"{case.url}{query}", json=body, headers=auth_headers)


def _written_models(kb_index):
    return [c.kwargs.get("embeddings_model") for c in kb_index.update_index.call_args_list]


def _assert_model_not_written(case, kb_index):
    if case.gated:
        kb_index.update_index.assert_not_called()
    else:
        assert not any(_written_models(kb_index))


def _assert_rejected(response, kb_index):
    assert response.status_code == 422
    assert response.json()["error"]["message"] == REJECTION_MESSAGE
    kb_index.update_index.assert_not_called()


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.type)
def test_persists_with_full_reindex(case, client, auth_headers, kb_index):
    response = _put(client, case, auth_headers, kb_index, model=NEW_MODEL, query="?full_reindex=true")

    assert response.status_code == 200
    assert kb_index.update_index.call_args.kwargs["embeddings_model"] == NEW_MODEL


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.type)
def test_changed_without_full_reindex_is_422(case, client, auth_headers, kb_index):
    response = _put(client, case, auth_headers, kb_index, model=NEW_MODEL)

    _assert_rejected(response, kb_index)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.type)
def test_unchanged_is_accepted(case, client, auth_headers, kb_index):
    response = _put(client, case, auth_headers, kb_index, model=STORED_MODEL)

    assert response.status_code == 200


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.type)
def test_legacy_null_stored_is_compared_as_default(case, client, auth_headers, kb_index):
    same_as_default = _put(client, case, auth_headers, kb_index, model=DEFAULT_MODEL, stored=None)
    kb_index.update_index.reset_mock()
    other_than_default = _put(client, case, auth_headers, kb_index, model=NEW_MODEL, stored=None)

    assert same_as_default.status_code == 200
    _assert_rejected(other_than_default, kb_index)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.type)
def test_omitted_leaves_model(case, client, auth_headers, kb_index):
    response = _put(client, case, auth_headers, kb_index, model="omit")

    assert response.status_code == 200
    _assert_model_not_written(case, kb_index)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.type)
def test_empty_is_ignored(case, client, auth_headers, kb_index):
    response = _put(client, case, auth_headers, kb_index, model="")

    assert response.status_code == 200
    _assert_model_not_written(case, kb_index)


@pytest.mark.parametrize("case,flags", INCREMENTAL_CASES, ids=[f"{c.type}-{f}" for c, f in INCREMENTAL_CASES])
def test_incremental_flag_cases_are_rejected(case, flags, client, auth_headers, kb_index):
    """Incremental reindex keeps old vectors, so it is not a full reindex even when full_reindex=true is also sent."""
    query = "?incremental_reindex=true" if flags == "incremental" else "?full_reindex=true&incremental_reindex=true"

    response = _put(client, case, auth_headers, kb_index, model=NEW_MODEL, query=query)

    _assert_rejected(response, kb_index)


def test_jira_rejection_has_no_side_effects(client, auth_headers, kb_index):
    case = CASES[0]
    mocks = {}

    response = _put(
        client,
        Case(**{**case.__dict__, "body": {**case.body, "custom_fields": ["Sprint"]}}),
        auth_headers,
        kb_index,
        model=NEW_MODEL,
        mocks=mocks,
    )

    _assert_rejected(response, kb_index)
    mocks["SettingsService.get_jira_creds"].assert_not_called()
    mocks["JiraDatasourceProcessor"].check_jira_query.assert_not_called()


def _google_put(client, auth_headers, kb_index, *, body, query=""):
    with (
        patch(f"{_GOOGLE}.KnowledgeBaseIndexInfo.filter_by_project_and_repo", return_value=[kb_index]),
        patch(f"{_GOOGLE}.GoogleDocDatasourceProcessor") as processor,
    ):
        response = client.put(
            f"/v1/index/knowledge_base/google{query}",
            json={"name": "idx", "project_name": "proj", **body},
            headers=auth_headers,
        )
    return response, processor


def test_google_put_metadata_only_calls_update_index_without_reindex(client, auth_headers, kb_index):
    response, processor = _google_put(client, auth_headers, kb_index, body={"description": "new"})

    assert response.status_code == 200
    kb_index.update_index.assert_called_once()
    assert kb_index.update_index.call_args.kwargs["description"] == "new"
    processor.assert_not_called()


def test_google_put_full_reindex_builds_processor_from_stored_index(client, auth_headers, kb_index):
    kb_index.repo_name = "idx"
    kb_index.project_name = "proj"
    kb_index.google_doc_link = "https://docs.google.com/document/d/abc/edit"
    kb_index.setting_id = "google-integration"

    response, processor = _google_put(client, auth_headers, kb_index, body={}, query="?full_reindex=true")

    assert response.status_code == 200
    kwargs = processor.call_args.kwargs
    assert kwargs["index_info"] is kb_index
    assert kwargs["google_doc"] == kb_index.google_doc_link
    assert kwargs["setting_id"] == "google-integration"
    processor.return_value.schedule.assert_called_once()
