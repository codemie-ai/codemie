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

import math
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from sqlalchemy import ColumnElement, false, true
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import Select
from sqlmodel import select, or_, and_, Session, func, case

from codemie.configs import config
from codemie.core.ability import Ability
from codemie.core.models import CreatedByUser
from codemie.rest_api.models.assistant import Assistant, AssistantListResponse, AssistantRequest, AssistantSortBy
from codemie.rest_api.models.index import SortOrder
from codemie.rest_api.models.mcp_server_rows import AssistantMcpServer
from codemie.rest_api.security.user import User, same_project_name
from codemie.service.assistant.list_access import (
    ListAccessShape,
    assistant_created_by_condition,
    default_list_access,
)
from codemie.service.filter.filter_services import AssistantFilter
from codemie.service.mcp.link_predicate import count_assets_using_config

PAGE_POSITION = "page_position"


class AssistantScope(str, Enum):
    """Defines the scope of assistants to query."""

    PROJECT_WITH_MARKETPLACE = "project_with_marketplace"
    VISIBLE_TO_USER = "visible_to_user"
    CREATED_BY_USER = "created_by_user"
    MARKETPLACE = "marketplace"
    ALL = "all"
    TEMPLATES = "templates"


class AssistantRepository:
    """
    Repository for managing Assistant entities.

    This class provides CRUD operations and query capabilities for Assistant objects,
    supporting both local and remote assistants.
    """

    DEFAULT_PER_PAGE = 10_000

    _NAME_FIELD = "name.keyword"
    _PROJECT_FIELD = "project.keyword"
    _SHARED_FIELD = "shared"
    _CREATOR_FIELD = "creator.keyword"
    _IS_GLOBAL_FIELD = "is_global"
    _CREATED_BY_FIELD = "created_by.id.keyword"
    _UPDATE_DATE_FIELD = "update_date"
    _DATE_ORDER = "desc"

    @staticmethod
    def _build_sort_column(sort_by: AssistantSortBy | None, sort_order: SortOrder) -> Any | None:
        """Return a SQLAlchemy ORDER BY expression for the given sort field and direction."""
        if sort_by is None:
            return None
        column_map = {
            AssistantSortBy.USAGE: Assistant.unique_users_count,
            AssistantSortBy.LIKES: Assistant.unique_likes_count,
            AssistantSortBy.DISLIKES: Assistant.unique_dislikes_count,
            AssistantSortBy.NAME: Assistant.name,
        }
        col = column_map[sort_by]
        # NULLs sort as smallest values: NULLS FIRST for ASC, NULLS LAST for DESC.
        # For metric fields (usage/likes/dislikes) NULL means "no data yet", which the
        # user perceives as 0, so it must sit at the low end of the range in both
        # directions instead of always at the end.
        if sort_order == SortOrder.ASC:
            return col.asc().nullsfirst()
        return col.desc().nullslast()

    @staticmethod
    def _apply_sort_to_query(
        query: Select[tuple[Assistant]],
        scope: "AssistantScope",
        sort_by: AssistantSortBy | None,
        sort_order: SortOrder,
        group_by_is_global: bool,
    ) -> Select[tuple[Assistant]]:
        """Apply ORDER BY clauses to a select statement based on scope and sort params."""
        sort_col = AssistantRepository._build_sort_column(sort_by, sort_order)
        if scope == AssistantScope.MARKETPLACE:
            if sort_col is not None:
                return query.order_by(
                    sort_col,
                    Assistant.update_date.desc().nullslast(),
                    Assistant.id.asc(),
                )
            return query.order_by(
                Assistant.unique_users_count.desc().nullslast(),
                Assistant.clone_count.desc().nullslast(),  # Secondary popularity signal
                Assistant.update_date.desc().nullslast(),
                Assistant.id.asc(),
            )
        if scope == AssistantScope.PROJECT_WITH_MARKETPLACE:
            if sort_col is not None and not group_by_is_global:
                return query.order_by(
                    sort_col,
                    Assistant.update_date.desc().nullslast(),
                    Assistant.id.asc(),
                )
            if sort_col is not None and group_by_is_global:
                return query.order_by(
                    Assistant.is_global.asc(),
                    sort_col,
                    Assistant.update_date.desc().nullslast(),
                    Assistant.id.asc(),
                )
            if sort_col is None and not group_by_is_global:
                return query.order_by(
                    Assistant.unique_users_count.desc().nullslast(),
                    Assistant.clone_count.desc().nullslast(),  # Secondary popularity signal
                    Assistant.update_date.desc().nullslast(),
                    Assistant.id.asc(),
                )
            return query.order_by(
                Assistant.is_global.asc(),
                case(
                    (Assistant.is_global == True, Assistant.unique_users_count),  # noqa: E712
                    else_=0,
                )
                .desc()
                .nullslast(),
                case(
                    (Assistant.is_global == True, Assistant.clone_count),  # noqa: E712
                    else_=0,
                )
                .desc()
                .nullslast(),
                Assistant.update_date.desc().nullslast(),
                Assistant.id.asc(),
            )
        return query.order_by(Assistant.update_date.desc().nullslast(), Assistant.id.asc())

    def query(  # noqa: PLR0913 - keyword options of one list call with no natural parameter object
        self,
        user: User,
        scope: AssistantScope = AssistantScope.VISIBLE_TO_USER,
        filters: Dict[str, Any] = None,
        page: int = 0,
        per_page: int = DEFAULT_PER_PAGE,
        minimal_response: bool = False,
        apply_scope: bool = True,
        sort_by: Optional[AssistantSortBy] = None,
        sort_order: SortOrder = SortOrder.DESC,
        group_by_is_global: bool = True,
        access: ListAccessShape | None = None,
    ) -> Dict[str, Any]:
        """
        Query assistants based on specified criteria.

        Args:
            user: The user making the request
            scope: The scope of assistants to retrieve (visible to user or created by user)
            filters: Optional filters to apply to the query
            page: Page number for pagination
            per_page: Number of items per page
            minimal_response: Whether to return minimal response data
            apply_scope: Whether to apply the scope and the access, default is True.
                project_with_marketplace always applies both
            access: The access to compose with the scope; the repository builds today's rule when absent

        Returns:
            Dictionary containing assistants data and pagination metadata
        """
        if access is None:
            access = default_list_access(user)
        with Session(Assistant.get_engine()) as session:
            query = self._scoped_query(user, scope, filters, apply_scope, access)

            # EPMCDME-13980: The multi-field wildcard search filter injects an ORDER BY
            # priority_case (title matches before description matches). Explicit metric
            # sorts (likes/dislikes/usage) must apply to the full result set, so clear
            # the filter's ordering. For sort_by=NAME we keep the priority CASE so name
            # ordering happens within each priority group (title matches A→Z, then
            # description-only matches A→Z). No sort_by → priority ordering preserved.
            if sort_by is not None and sort_by != AssistantSortBy.NAME:
                query = query.order_by(None)

            # Apply sorting
            query = self._apply_sort_to_query(query, scope, sort_by, sort_order, group_by_is_global)

            # Apply pagination
            total = session.exec(select(func.count()).select_from(query.subquery()), params=access.params).one()

            # Execute query
            row_verbs = None
            if access.verbs is None:
                assistants = session.exec(query.offset(page * per_page).limit(per_page), params=access.params).all()
            else:
                rows = session.exec(self._page_with_verbs(query, page, per_page, access), params=access.params).all()
                assistants = [row[0] for row in rows]
                row_verbs = [row[1] for row in rows]

            # One Ability for the page: it reads the user's named grants once, not once per row
            ability = Ability(user)

        pages = math.ceil(total / per_page)

        meta = {"page": page, "per_page": per_page, "total": total, "pages": pages}

        # Add user abilities to each result
        for item in assistants:
            item.user_abilities = ability.list(item)

        # Convert to response model if needed
        response_wrapper = AssistantListResponse if minimal_response else Assistant
        if response_wrapper != Assistant:
            assistants = [response_wrapper(**entry.model_dump()) for entry in assistants]

        if row_verbs is not None:
            for item, verbs in zip(assistants, row_verbs, strict=True):
                setattr(item, access.row_attribute, verbs)

        return {"data": assistants, "pagination": meta}

    def _scoped_query(
        self,
        user: User,
        scope: AssistantScope,
        filters: dict[str, Any] | None,
        apply_scope: bool,
        access: ListAccessShape,
    ) -> Select:
        if scope == AssistantScope.PROJECT_WITH_MARKETPLACE:
            return select(Assistant).where(
                self._project_with_marketplace_condition(user, filters, access), access.filter
            )
        query = select(Assistant)
        if apply_scope:
            query = self._apply_scope_and_access(query, user, scope, access)
        if filters:
            query = self._apply_custom_filters(query, user, scope, filters, access)
        return query

    @staticmethod
    def _page_with_verbs(query: Select[tuple[Assistant]], page: int, per_page: int, access: ListAccessShape) -> Select:
        """Select one page of assistants with the verbs of each row."""
        position = func.row_number().over(order_by=query._order_by_clauses).label(PAGE_POSITION)
        inner = query.add_columns(position).offset(page * per_page).limit(per_page).subquery(access.page_alias)
        return select(aliased(Assistant, inner), access.verbs).order_by(inner.c[PAGE_POSITION])

    @staticmethod
    def update(assistant: Assistant, assistant_request: AssistantRequest, user: User) -> Optional[Assistant]:
        """
        Update an assistant with new data.

        Args:
            assistant: The assistant to update
            assistant_request: The new assistant data
            user: The user making the request

        Returns:
            The updated assistant
        """
        old_project_name = assistant.project
        assistant.update_assistant(assistant_request, user)

        if assistant.project != old_project_name and not assistant.is_global:
            AssistantRepository._prune_ms_teams_assistant_id_on_project_move(str(assistant.id), assistant.project)

        return assistant

    @staticmethod
    def _prune_ms_teams_assistant_id_on_project_move(assistant_id: str, new_project_name: str) -> None:
        """Drop a moved assistant's id from every ms_teams settings row outside its new project.

        The ms_teams assistant_ids list has no FK/cascade to the assistant, so a project move
        must be reflected explicitly or a stale reference lingers. Failures are logged, not
        raised — this is best-effort cleanup and must never fail the assistant update itself.
        """
        from codemie.configs.logger import logger
        from codemie.rest_api.models.settings import Settings

        try:
            pruned = Settings.prune_ms_teams_assistant_id(assistant_id, keep_project_name=new_project_name)
            if pruned:
                logger.info(
                    f"Pruned assistant {assistant_id} from {pruned} ms_teams settings row(s) after project move"
                )
        except Exception as e:
            logger.warning(f"Failed to prune ms_teams assistant_ids after moving assistant {assistant_id}: {e}")

    @staticmethod
    def enrich_system_prompt_history(assistant: Assistant) -> Assistant:
        """
        Populate system_prompt_history from AssistantConfiguration versions.

        This method builds the system_prompt_history list from version configurations,
        making it the single source of truth for prompt changes. Only versions where
        the system_prompt actually changed are included in the history.

        Args:
            assistant: The assistant to enrich

        Returns:
            The assistant with populated system_prompt_history
        """
        from codemie.rest_api.models.assistant import AssistantConfiguration, SystemPromptHistory

        # Skip if assistant doesn't have an ID (not saved yet)
        if not assistant.id:
            return assistant

        try:
            # Get all version configurations for this assistant
            configs = AssistantConfiguration.get_version_history(
                assistant_id=assistant.id,
                page=0,
                per_page=1000,  # Get all versions
            )

            # Build history from configurations, only including versions where system_prompt changed
            history = []
            last_system_prompt = assistant.system_prompt

            for config in configs:
                # Skip if this is the current version (it's already in assistant.system_prompt)
                if config.version_number == getattr(assistant, 'version_count', 1):
                    continue

                # Only add to history if the system_prompt is different from the last one we checked
                if config.system_prompt != last_system_prompt:
                    history.append(
                        SystemPromptHistory(
                            system_prompt=config.system_prompt,
                            date=config.created_date,
                            created_by=config.created_by,
                        )
                    )

                # Update last_system_prompt for next iteration
                last_system_prompt = config.system_prompt

            # Set the enriched history
            assistant.system_prompt_history = history

        except Exception as e:
            # If anything goes wrong, keep existing history (backward compatibility)
            from codemie.configs.logger import logger

            logger.warning(f"Failed to enrich system_prompt_history for assistant {assistant.id}: {e}")

        return assistant

    @staticmethod
    def increment_usage_count(assistant: Assistant, count: Optional[int] = None) -> Assistant:
        """
        Update the unique users count for an assistant without updating the update_date.

        Args:
            assistant: The assistant to update
            count: The new count of unique users (if None, increments by 1)

        Returns:
            The updated assistant
        """
        # Fetch fresh assistant from database to ensure it's session-tracked
        fresh_assistant = Assistant.find_by_id(assistant.id)
        if not fresh_assistant:
            from codemie.configs.logger import logger

            logger.warning(
                f"Unable to fetch assistant {assistant.id} for usage count update. "
                "This may indicate the assistant was deleted or is detached from the session."
            )
            # Return original assistant unchanged
            return assistant

        # Calculate the new count
        current_count = fresh_assistant.unique_users_count or 0
        new_count = count if count is not None else current_count + 1

        # Update the unique_users_count field
        fresh_assistant.unique_users_count = new_count
        fresh_assistant.save()
        return fresh_assistant

    @staticmethod
    def update_reaction_counts(assistant: Assistant, likes_count: int, dislikes_count: int) -> Assistant:
        """
        Update both like and dislike counts for an assistant in a single database operation.

        Args:
            assistant: The assistant to update
            likes_count: The new count of unique likes
            dislikes_count: The new count of unique dislikes

        Returns:
            The updated assistant
        """
        # Fetch fresh assistant from database to ensure it's session-tracked
        fresh_assistant = Assistant.find_by_id(assistant.id)
        if not fresh_assistant:
            from codemie.configs.logger import logger

            logger.warning(
                f"Unable to fetch assistant {assistant.id} for reaction count update. "
                "This may indicate the assistant was deleted or is detached from the session."
            )
            # Return original assistant unchanged
            return assistant

        # Update the counts
        fresh_assistant.unique_likes_count = likes_count
        fresh_assistant.unique_dislikes_count = dislikes_count

        fresh_assistant.save()
        return fresh_assistant

    @staticmethod
    def update_clone_count(assistant_id: str) -> None:
        """
        Recompute and persist the clone count for an assistant atomically, deriving it
        directly from assistant_clone_event in a single UPDATE. Avoids the read-modify-write
        race a fetch-then-overwrite sequence would have under concurrent clone requests.

        Args:
            assistant_id: The id of the assistant to update
        """
        from sqlalchemy import update

        from codemie.rest_api.models.usage.assistant_clone_event import AssistantCloneEventSQL

        clone_count_subquery = (
            select(func.count())
            .select_from(AssistantCloneEventSQL)
            .where(AssistantCloneEventSQL.assistant_id == assistant_id)
            .scalar_subquery()
        )
        with Session(Assistant.get_engine()) as session:
            session.execute(
                update(Assistant).where(Assistant.id == assistant_id).values(clone_count=clone_count_subquery)
            )
            session.commit()

    def get_users(
        self,
        user: User,
        scope: AssistantScope = AssistantScope.VISIBLE_TO_USER,
    ) -> list[CreatedByUser]:
        """
        Get list of users who created assistants

        Args:
            user: The user making the request
            scope: The scope of assistants to consider

        Returns:
            List of unique users who created assistants within the specified scope,
            excluding None values and users with empty names
        """
        with Session(Assistant.get_engine()) as session:
            # Use select expression with distinct to get unique created_by values
            query = select(Assistant.created_by).distinct()
            params: Mapping[str, Any] = {}

            if scope != AssistantScope.PROJECT_WITH_MARKETPLACE:
                access = default_list_access(user)
                query = self._apply_scope_and_access(query, user, scope, access)
                params = access.params

            # Execute the query and get results
            result = session.exec(query, params=params).all()

            # Filter out None values and users with empty names
            return [user for user in result if user and user.name]

    def delete(self, id_: str) -> None:
        """
        Delete an assistant by ID.

        Args:
            id_: The ID of the assistant to delete
        """
        Assistant.delete_assistant(assistant_id=id_)

    @staticmethod
    def _merge_assistants(local_assistants: List[Assistant], remote_assistants: List[Assistant]) -> List[Assistant]:
        """Merge local and remote assistants, ensuring proper ordering by update_date"""
        all_assistants = local_assistants + remote_assistants
        # Sort by update_date in descending order
        return sorted(all_assistants, key=lambda x: x.update_date if x.update_date else datetime.min, reverse=True)

    def _scope_condition(
        self, user: User, scope: AssistantScope, access: ListAccessShape
    ) -> ColumnElement[bool] | None:
        """
        The condition a scope adds by itself, with no access rule in it.

        Args:
            user: The user making the request
            scope: The scope of assistants to retrieve
            access: The access the scope is composed with

        Returns:
            SQL condition of the scope, or None when the scope adds nothing
        """
        if scope == AssistantScope.VISIBLE_TO_USER:
            return Assistant.is_global == false()
        if scope == AssistantScope.CREATED_BY_USER:
            return self._created_by_user_condition(user)
        if scope == AssistantScope.MARKETPLACE:
            return self._get_marketplace_condition(user, access)
        return None

    def count_linked_by_mcp_config(self, session: Session, config_ids: list[str]) -> dict[str, int]:
        """
        Count the assistants that use each given MCP config, over all assistants.

        Counted are `assistant_mcp_servers` rows matching `uses_catalogue_clause` (enabled, catalogue id,
        custom copies included).
        Version snapshots keep their servers as JSON and are not counted. One grouped query for all ids.

        Returns:
            Mapping of config id to the number of distinct assistants using it (0 when none)
        """
        return count_assets_using_config(session, AssistantMcpServer, AssistantMcpServer.assistant_id, config_ids)

    def _apply_scope_and_access(
        self, query: Select, user: User, scope: AssistantScope, access: ListAccessShape
    ) -> Select:
        """
        Apply the scope's own condition AND the access filter, once.

        Args:
            query: The base query to modify
            user: The user making the request
            scope: The scope of assistants to retrieve
            access: The access to compose with the scope

        Returns:
            Modified query with the scope and the access applied
        """
        scope_condition = self._scope_condition(user, scope, access)
        if scope_condition is None:
            return query.where(access.filter)
        return query.where(scope_condition, access.filter)

    def _get_marketplace_condition(self, user: User, access: ListAccessShape) -> ColumnElement[bool]:
        """
        Get the marketplace scope condition (reusable helper).

        For external users, when the access keeps the limit: global assistants from allowed projects
        and the user's own applications
        For everyone else: all global assistants

        Args:
            user: The user making the request
            access: The access the scope is composed with

        Returns:
            SQL condition for marketplace assistants
        """
        base_filter = Assistant.is_global == true()

        if access.external_user_limit and user.is_external_user:
            allowed_projects = list(set(config.EXTERNAL_USER_ALLOWED_PROJECTS + user.project_names))
            return and_(base_filter, Assistant.project.in_(allowed_projects))

        return base_filter

    def _apply_custom_filters(
        self, query: Select, user: User, scope: AssistantScope, filters: dict[str, Any], access: ListAccessShape
    ) -> Select:
        personal_grant = (
            self._personal_project_grant_condition(user, filters, access)
            if scope == AssistantScope.VISIBLE_TO_USER
            else None
        )
        if personal_grant is not None:
            # Assistants shared by name also show under the recipient's personal project
            query = query.where(or_(Assistant.project.in_(self._project_filter_values(filters)), personal_grant))
            filters = {k: v for k, v in filters.items() if k != "project"}
        return AssistantFilter.add_sql_filters(
            query, model_class=Assistant, raw_filters=filters, is_admin=user.is_admin
        )

    @staticmethod
    def _project_filter_values(filters: Dict[str, Any] | None) -> list:
        project = (filters or {}).get("project")
        return project if isinstance(project, list) else [project]

    def _personal_project_grant_condition(
        self, user: User, filters: dict[str, Any] | None, access: ListAccessShape
    ) -> ColumnElement[bool] | None:
        """Not global AND the access's path term when the project filter targets the user's personal project, else None.

        The personal project is named after the user's email; assistants shared with the user by name
        belong there regardless of the project they were created in.
        """
        if not user.email or not any(
            isinstance(value, str) and same_project_name(value, user.email)
            for value in self._project_filter_values(filters)
        ):
            return None
        return and_(Assistant.is_global == false(), access.path_term)

    @staticmethod
    def _with_filters(condition: ColumnElement[bool], user: User, filters: dict[str, Any]) -> ColumnElement[bool]:
        return AssistantFilter.add_sql_filters(
            select(Assistant).where(condition), model_class=Assistant, raw_filters=filters, is_admin=user.is_admin
        ).whereclause

    def _project_with_marketplace_condition(
        self, user: User, filters: dict[str, Any] | None, access: ListAccessShape
    ) -> ColumnElement[bool]:
        """
        The scope condition of project assistants combined with marketplace assistants, with no access rule in it.

        Shows:
        - Non-global assistants from the specified project (with project filtering)
        - All global assistants (without project filtering)
        - Non-global assistants on the access's path term, under the user's personal project

        Args:
            user: The user making the request
            filters: Filters to apply; without a 'project' key the non-global part is not narrowed to a project
            access: The access the scope is composed with

        Returns:
            SQL condition: (non-global with all filters) OR (global with filters except project) [OR personal part]
        """
        filters = filters or {}
        marketplace_filters = {k: v for k, v in filters.items() if k != 'project'}

        conditions = [
            self._with_filters(Assistant.is_global == false(), user, filters),
            self._with_filters(self._get_marketplace_condition(user, access), user, marketplace_filters),
        ]

        personal_grant = self._personal_project_grant_condition(user, filters, access)
        if personal_grant is not None:
            conditions.append(self._with_filters(personal_grant, user, marketplace_filters))

        return or_(*conditions)

    def _created_by_user_condition(self, user: User):
        """
        Condition to check if an assistant was created by the user.

        Args:
            user: The user to check against

        Returns:
            SQL condition for assistants created by the user
        """
        return assistant_created_by_condition(user)
