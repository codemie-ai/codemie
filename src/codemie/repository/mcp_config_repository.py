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

"""Repository for the MCP server config list: filter, sort and page in SQL (EPMCDME-15540)."""

from __future__ import annotations

from typing import Literal

from sqlalchemy import ColumnElement, collate, false
from sqlmodel import Session, func, or_, select

from codemie.core.db_utils import escape_like_wildcards
from codemie.rest_api.models.mcp_config import MCPConfig, MCPConfigListFilters, MCPConfigSortBy


class MCPConfigRepository:
    """Repository for MCP config list queries (sync SQLModel)."""

    # Case-insensitive name; ties are broken by id in query_configs.
    _SORT_COLUMN_MAP: dict[str, ColumnElement[str]] = {
        "name": func.lower(MCPConfig.name),
    }

    @staticmethod
    def _apply_filters(query, filters: MCPConfigListFilters):
        """Apply every list filter to an MCPConfig SELECT. The only place conditions are added."""
        # PostgreSQL text cannot hold a NUL, so a NUL term can match nothing; the driver would reject it.
        if (filters.search and "\x00" in filters.search) or (filters.category and "\x00" in filters.category):
            return query.where(false())

        if filters.category:
            query = query.where(MCPConfig.categories.contains([filters.category]))

        if filters.search:
            pattern = f"%{escape_like_wildcards(filters.search)}%"
            query = query.where(
                or_(
                    MCPConfig.name.ilike(pattern, escape="\\"),
                    MCPConfig.description.ilike(pattern, escape="\\"),
                )
            )

        if filters.is_public is not None:
            query = query.where(MCPConfig.is_public.is_(filters.is_public))

        if filters.active_only:
            query = query.where(MCPConfig.is_active.is_(True))

        return query

    def count_configs(self, session: Session, filters: MCPConfigListFilters) -> int:
        """Count MCP configs matching the filters (no pagination)."""
        query = self._apply_filters(select(MCPConfig), filters)
        return session.exec(select(func.count()).select_from(query.subquery())).one()

    def query_configs(  # noqa: PLR0913 - flat filters mirror the query params
        self,
        session: Session,
        filters: MCPConfigListFilters,
        page: int = 0,
        per_page: int = 20,
        *,
        sort_by: MCPConfigSortBy | None = None,
        sort_order: Literal["asc", "desc"] = "asc",
    ) -> list[MCPConfig]:
        """Return one page of MCP configs matching the filters.

        Without ``sort_by`` the order is the name in code-point order (``COLLATE "C"``), then id; ``sort_order`` is
        ignored there. With ``sort_by`` the name is case-insensitive and follows ``sort_order``, with id ascending
        as the tie-breaker.
        """
        query = self._apply_filters(select(MCPConfig), filters)
        if sort_by is None:
            order_by = (collate(MCPConfig.name, "C").asc(), MCPConfig.id.asc())
        else:
            sort_column = self._SORT_COLUMN_MAP[sort_by]
            primary = sort_column.desc() if sort_order == "desc" else sort_column.asc()
            order_by = (primary, MCPConfig.id.asc())
        query = query.order_by(*order_by)
        return list(session.exec(query.offset(page * per_page).limit(per_page)).all())


mcp_config_repository = MCPConfigRepository()
