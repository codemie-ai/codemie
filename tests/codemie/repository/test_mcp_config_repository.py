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

"""Unit tests for EPMCDME-15540: SQL filter, sort and paging built by MCPConfigRepository."""

import re
from unittest.mock import MagicMock

from sqlalchemy.dialects import postgresql
from sqlmodel import Session

from codemie.repository.mcp_config_repository import mcp_config_repository
from codemie.rest_api.models.mcp_config import MCPConfig, MCPConfigListFilters

T = MCPConfig.__table__.fullname
# Default order: name in code-point order (COLLATE "C"), then id.
DEFAULT_ORDER = f'{T}.name collate "c" asc, {T}.id asc'
ORDER_NAME_ASC = f"lower({T}.name) asc, {T}.id asc"


def _compile(statement, literal_binds: bool = True) -> tuple[str, dict]:
    compiled = statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": literal_binds},
    )
    return re.sub(r"\s+", " ", str(compiled)).lower(), dict(compiled.params)


def _run(method: str, filters: MCPConfigListFilters | None = None, **kwargs):
    """Call the repository method against a mock session and return the compiled statement."""
    session = MagicMock(spec=Session)
    session.exec.return_value.all.return_value = []
    session.exec.return_value.one.return_value = 0
    getattr(mcp_config_repository, method)(session, filters or MCPConfigListFilters(), **kwargs)
    return session.exec.call_args[0][0]


def _page_where(filters: MCPConfigListFilters) -> str:
    sql, _ = _compile(_run("query_configs", filters), literal_binds=False)
    if " where " not in sql:
        return ""
    return sql.split(" where ", 1)[1].split(" order by ", 1)[0]


def _order_by(**kwargs) -> str:
    sql, _ = _compile(_run("query_configs", **kwargs))
    order_by = sql.split(" order by ", 1)[1]
    return re.split(r" limit ", order_by, maxsplit=1)[0]


class TestQueryConfigsOrdering:
    def test_default_order_is_name_c_collation_then_id(self):
        assert _order_by() == DEFAULT_ORDER

    def test_sort_order_is_ignored_without_sort_by(self):
        assert _order_by(sort_order="desc") == DEFAULT_ORDER

    def test_sort_by_name_asc(self):
        assert _order_by(sort_by="name") == ORDER_NAME_ASC

    def test_sort_by_name_desc_keeps_id_ascending(self):
        assert _order_by(sort_by="name", sort_order="desc") == f"lower({T}.name) desc, {T}.id asc"

    def test_paging_renders_limit_and_offset(self):
        sql, _ = _compile(_run("query_configs", page=2, per_page=5))
        assert "limit 5 offset 10" in sql


class TestApplyFiltersWhere:
    def test_active_only_true_adds_is_active(self):
        assert f"{T}.is_active" in _page_where(MCPConfigListFilters(active_only=True))

    def test_active_only_false_omits_is_active(self):
        assert f"{T}.is_active" not in _page_where(MCPConfigListFilters(active_only=False))

    def test_is_public_none_adds_no_condition(self):
        assert f"{T}.is_public" not in _page_where(MCPConfigListFilters(is_public=None))

    def test_is_public_true_adds_condition(self):
        assert f"{T}.is_public" in _page_where(MCPConfigListFilters(is_public=True))

    def test_category_uses_array_containment(self):
        sql = _page_where(MCPConfigListFilters(category="db"))
        assert f"{T}.categories @>" in sql

    def test_search_matches_name_or_description_with_escaped_pattern(self):
        filters = MCPConfigListFilters(search="a%b")
        sql, params = _compile(_run("query_configs", filters), literal_binds=False)
        assert sql.count(" ilike ") == 2
        # The rendered backslash literal depends on the server's standard_conforming_strings, so count the clause only.
        assert sql.count(" escape ") == 2
        assert "%a\\%b%" in params.values()

    def test_empty_search_adds_no_condition(self):
        sql = _page_where(MCPConfigListFilters(search=""))
        assert "ilike" not in sql

    def test_empty_category_adds_no_condition(self):
        assert "@>" not in _page_where(MCPConfigListFilters(category=""))

    def test_nul_in_search_yields_false(self):
        sql = _page_where(MCPConfigListFilters(search="a\x00"))
        assert "false" in sql
        assert "ilike" not in sql

    def test_nul_in_category_yields_false(self):
        sql = _page_where(MCPConfigListFilters(category="\x00"))
        assert "false" in sql
        assert "@>" not in sql


class TestCountConfigs:
    def test_count_has_no_order_by(self):
        sql, _ = _compile(_run("count_configs"))
        assert "order by" not in sql

    def test_count_uses_same_where_as_page(self):
        filters = MCPConfigListFilters(category="db", search="x", is_public=True)
        count_sql, _ = _compile(_run("count_configs", filters), literal_binds=False)
        assert _page_where(filters) in count_sql
