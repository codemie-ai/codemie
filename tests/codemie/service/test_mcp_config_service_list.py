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

"""MCPConfigService.list_configs passes filters, sort and paging to the repository (EPMCDME-15540)."""

from unittest.mock import MagicMock, patch

from codemie.rest_api.models.mcp_config import MCPConfigListFilters
from codemie.service.mcp_config_service import MCPConfigService


def _call(**kwargs) -> tuple[dict, MagicMock, MagicMock, MagicMock]:
    """Run list_configs with a mocked session and repository.

    Returns the keyword arguments given to MCPConfigListResponse, the session, the repository and get_session.
    The response model is patched because it validates configs as MCPConfigResponse.
    """
    session = MagicMock(name="session")
    rows = [MagicMock(name="row1"), MagicMock(name="row2")]
    repo = MagicMock(name="repo")
    repo.count_configs.return_value = 7
    repo.query_configs.return_value = rows

    with (
        patch("codemie.service.mcp_config_service.get_session") as get_session,
        patch("codemie.service.mcp_config_service.mcp_config_repository", repo),
        patch(
            "codemie.service.mcp_config_service.MCPConfigListResponse",
            side_effect=lambda **fields: fields,
        ) as response_cls,
        patch.object(MCPConfigService, "_to_response", side_effect=lambda row: f"resp-{row._mock_name}"),
    ):
        get_session.return_value.__enter__.return_value = session
        kwargs.setdefault("include_counts", False)
        MCPConfigService.list_configs(user=MagicMock(), **kwargs)

    return response_cls.call_args.kwargs, session, repo, get_session


class TestListConfigsDelegation:
    def test_count_and_page_share_one_session(self):
        _, session, repo, _ = _call(page=1, per_page=2)
        assert repo.count_configs.call_args[0][0] is session
        assert repo.query_configs.call_args[0][0] is session

    def test_filters_are_passed_equal_to_both_queries(self):
        expected = MCPConfigListFilters(category="db", search="x", is_public=True, active_only=False)
        _, _, repo, _ = _call(category="db", search="x", is_public=True, active_only=False)
        assert repo.count_configs.call_args[0][1] == expected
        assert repo.query_configs.call_args[0][1] == expected

    def test_page_and_sort_are_passed_to_query(self):
        _, _, repo, _ = _call(page=3, per_page=5, sort_by="name", sort_order="desc")
        args, kwargs = repo.query_configs.call_args
        assert args[2:4] == (3, 5)
        assert kwargs == {"sort_by": "name", "sort_order": "desc"}

    def test_default_call_passes_no_sort_key_so_default_order_applies(self):
        _, _, repo, _ = _call()
        _, kwargs = repo.query_configs.call_args
        assert kwargs == {"sort_by": None, "sort_order": "asc"}

    def test_session_is_opened_via_get_session(self):
        _, _, _, get_session = _call()
        get_session.assert_called_once()


class TestListConfigsResponse:
    def test_total_comes_from_count_and_configs_from_page(self):
        fields, _, _, _ = _call(page=1, per_page=2)
        assert fields == {
            "total": 7,
            "configs": ["resp-row1", "resp-row2"],
            "page": 1,
            "per_page": 2,
        }


class TestListConfigsUsageSort:
    def test_usage_sort_reads_every_match_and_pages_in_memory(self):
        configs = [MagicMock(name=n, id=n) for n in ("a", "b", "c")]
        for config in configs:
            config.name = config.id
        repo = MagicMock()
        repo.count_configs.return_value = 3
        repo.query_configs.return_value = list(configs)
        counts = {"linked_assistants_count": {"a": 1, "b": 3, "c": 2}}

        with (
            patch("codemie.service.mcp_config_service.get_session"),
            patch("codemie.service.mcp_config_service.mcp_config_repository", repo),
            patch.object(MCPConfigService, "_linked_counts", return_value=counts),
            patch.object(MCPConfigService, "_to_response", side_effect=lambda row: MagicMock(id=row.id)),
            patch.object(MCPConfigService, "_apply_linked_counts"),
            patch("codemie.service.mcp_config_service.MCPConfigListResponse", side_effect=lambda **f: f) as response,
        ):
            MCPConfigService.list_configs(
                user=MagicMock(), page=1, per_page=2, include_counts=True, sort_by_usage="desc"
            )

        args, _ = repo.query_configs.call_args
        assert args[2:4] == (0, 3)
        fields = response.call_args.kwargs
        assert fields["total"] == 3
        assert [c.id for c in fields["configs"]] == ["a"]
