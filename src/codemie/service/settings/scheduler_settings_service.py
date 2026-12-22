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

"""Scheduler Settings Service for managing datasource cron scheduling."""

import hashlib
import threading
from contextlib import contextmanager
from collections.abc import Iterator
from typing import List, Optional
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from croniter import croniter
from apscheduler.triggers.cron import CronTrigger
from fastapi import status
from sqlalchemy import Engine, text
from sqlalchemy.orm.attributes import flag_modified
from sqlmodel import Session

from codemie.clients.postgres import PostgresClient
from codemie.configs import logger
from codemie.configs.config import config
from codemie.core.exceptions import ExtendedHTTPException
from codemie.rest_api.models.settings import CredentialValues, ProjectSetting, Settings, SettingType, UserSetting
from codemie.rest_api.security.user import User
from codemie.service.settings.base_settings import BaseSettingsService
from codemie.triggers.bindings.cron_stagger import RESOURCE_TYPE_DATASOURCE, stagger_cron
from codemie_tools.base.models import CredentialTypes

# Shared error message for invalid cron expressions
INVALID_CRON_EXPRESSION_MESSAGE = "Invalid cron expression"

# Alias prefix for datasource schedulers created by index router
DATASOURCE_SCHEDULE_ALIAS_PREFIX = "Schedule_"


def datasource_schedule_type(project_space_visible: bool | None) -> SettingType:
    """Ownership type of a datasource schedule: PROJECT when the datasource is shared, USER otherwise."""
    return SettingType.PROJECT if project_space_visible else SettingType.USER


# Longest a schedule change waits for another change to the same datasource before failing.
SCHEDULE_LOCK_TIMEOUT = "10s"

_lock_engine_holder: dict[str, Engine] = {}
_lock_engine_guard = threading.Lock()


def _get_lock_engine():
    """
    Dedicated engine the schedule lock takes its connection from.

    The lock holder runs reconciliation on the shared pool while it holds the lock. If lock waiters also
    drew from that pool, they could take every connection the holders need to finish and starve them.
    The pool is capped (`max_overflow=0`), so waiters queue here and never reach the shared pool.
    """
    engine = _lock_engine_holder.get("engine")
    if engine is None:
        with _lock_engine_guard:
            engine = _lock_engine_holder.get("engine")
            if engine is None:
                engine = PostgresClient.create_dedicated_engine(pool_size=config.CRON_SCHEDULER_MAX_WORKERS)
                _lock_engine_holder["engine"] = engine
    return engine


@contextmanager
def _datasource_schedule_lock(resource_id: str) -> Iterator[None]:
    """
    Serialize schedule changes of one datasource across threads and pods.

    A PostgreSQL transaction-level advisory lock, held on a connection of the dedicated lock engine until
    the block exits. Waiting is bounded by `SCHEDULE_LOCK_TIMEOUT`. It is not re-entrant: do not nest it
    for the same datasource.
    """
    digest = hashlib.sha256(f"codemie:datasource_schedule:{resource_id}".encode()).digest()
    lock_id = int.from_bytes(digest[:8], byteorder="big", signed=True)
    with Session(_get_lock_engine()) as session, session.begin():
        session.execute(text(f"set local lock_timeout = '{SCHEDULE_LOCK_TIMEOUT}'"))
        session.execute(text("select pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
        yield


def _find_persisted_datasource(resource_id: str):
    """
    The datasource as currently stored, or None when it does not exist.

    Callers may hold a copy loaded long ago (a processor keeps its own for a whole indexing run), so
    schedule ownership has to come from the stored row.
    """
    from codemie.rest_api.models.index import IndexInfo

    return IndexInfo.find_by_id(resource_id)


class SchedulerSettingsService(BaseSettingsService):
    """Service for managing scheduler settings for datasource reindexing."""

    @staticmethod
    def handle_schedule(
        user_id: str,
        project_name: str,
        resource_id: str,
        resource_name: str,
        cron_expression: str | None,
        resource_type: str = RESOURCE_TYPE_DATASOURCE,
        timezone: Optional[str] = None,
        setting_type: SettingType = SettingType.USER,
    ) -> Settings | None:
        """
        Handle scheduler creation, update, or deletion based on cron_expression value.

        Args:
            user_id: ID of the user
            project_name: Name of the project
            resource_id: ID of the resource (e.g., datasource ID)
            resource_name: Name of the resource (e.g., datasource name)
            cron_expression: Cron expression for scheduling, None or empty string to delete
            resource_type: Type of resource (default: "datasource")
            setting_type: Ownership type of the schedule, PROJECT for shared datasources, USER otherwise

        Returns:
            Settings object if created/updated, None if deleted or no action taken

        Behavior:
            - If cron_expression is non-empty string: Creates or updates schedule
            - If cron_expression is None or empty string: Deletes existing schedule
        """
        if cron_expression and cron_expression.strip():
            # Create or update the schedule
            return SchedulerSettingsService.create_or_update_schedule(
                user_id=user_id,
                project_name=project_name,
                resource_type=resource_type,
                resource_id=resource_id,
                resource_name=resource_name,
                cron_expression=cron_expression,
                is_enabled=True,
                timezone=timezone,
                setting_type=setting_type,
            )
        else:
            # Delete the schedule if it exists (cron_expression is None or empty)
            SchedulerSettingsService.delete_schedule(resource_id=resource_id)
            return None

    @staticmethod
    def create_or_update_schedule(  # noqa: PLR0913  # one argument per schedule attribute, passed by keyword
        user_id: str,
        project_name: str,
        resource_type: str,
        resource_id: str,
        resource_name: str,
        cron_expression: str,
        is_enabled: bool = True,
        timezone: Optional[str] = None,
        setting_type: SettingType = SettingType.USER,
    ) -> Settings | None:
        """
        Create or update scheduler setting for automatic datasource reindexing.

        Args:
            user_id: ID of the user creating the schedule
            project_name: Name of the project
            resource_type: Type of resource (e.g., "datasource")
            resource_id: ID of the resource (e.g., index_info.id)
            resource_name: Name of the resource (e.g., index_info.repo_name)
            cron_expression: Cron expression for scheduling (e.g., "0 9 * * *")
            is_enabled: Whether the schedule is enabled

        Returns:
            Settings object if created/updated, None if cron_expression is empty/None

        Raises:
            Exception: If there's an error creating/updating the schedule
        """
        if not cron_expression:
            logger.debug(f"Skipping scheduler creation for {resource_id}: no cron_expression provided")
            return None

        try:
            with _datasource_schedule_lock(resource_id):
                # A datasource that is not stored yet keeps the ownership the caller passed
                datasource = (
                    _find_persisted_datasource(resource_id) if resource_type == RESOURCE_TYPE_DATASOURCE else None
                )
                if datasource:
                    project_name = datasource.project_name
                    setting_type = datasource_schedule_type(datasource.project_space_visible)

                existing_schedules = SchedulerSettingsService._find_datasource_schedules(resource_id)

                if (
                    len(existing_schedules) == 1
                    and existing_schedules[0].project_name == project_name
                    and existing_schedules[0].setting_type == setting_type
                ):
                    existing_schedule = existing_schedules[0]
                    logger.info(f"Updating existing schedule for datasource {resource_id}")
                    SchedulerSettingsService._update_schedule_values(
                        existing_schedule, cron_expression, is_enabled, resource_name, timezone=timezone
                    )
                    flag_modified(existing_schedule, "credential_values")
                    existing_schedule.update()
                    return existing_schedule

                # Keep the original creator as the run identity when replacing an existing schedule
                owner_id = existing_schedules[0].user_id if existing_schedules else user_id
                new_schedule = SchedulerSettingsService._create_new_schedule(
                    user_id=owner_id,
                    project_name=project_name,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    resource_name=resource_name,
                    cron_expression=cron_expression,
                    is_enabled=is_enabled,
                    timezone=timezone,
                    setting_type=setting_type,
                )
                if existing_schedules:
                    logger.info(f"Replacing schedule for datasource {resource_id}")
                    return SchedulerSettingsService._replace_schedules(existing_schedules, new_schedule)

                logger.info(f"Creating new schedule for datasource {resource_id}")
                new_schedule.save()
                return new_schedule

        except Exception as e:
            logger.error(f"Failed to create/update schedule for datasource {resource_id}: {e}", exc_info=True)
            raise

    @staticmethod
    def _find_datasource_schedules(resource_id: str) -> List[Settings]:
        """
        Find all index router schedules of a datasource, across projects and owners, newest first.

        Only rows with alias starting with DATASOURCE_SCHEDULE_ALIAS_PREFIX are returned, so schedules
        from other integrations are never touched.
        """
        schedules = [
            setting
            for setting in Settings.find_all_by_resource_id(CredentialTypes.SCHEDULER, resource_id)
            if setting.alias and setting.alias.startswith(DATASOURCE_SCHEDULE_ALIAS_PREFIX)
        ]
        return sorted(schedules, key=lambda s: s.update_date or datetime.min, reverse=True)

    @staticmethod
    def _update_schedule_values(
        schedule: Settings,
        cron_expression: str,
        is_enabled: bool,
        resource_name: str,
        timezone: Optional[str] = None,
    ):
        # Update credential values
        for cred in schedule.credential_values:
            if cred.key == "schedule":
                cred.value = cron_expression
            elif cred.key == "is_enabled":
                cred.value = is_enabled
            elif cred.key == "timezone" and timezone is not None:
                cred.value = timezone

        # Add timezone credential if provided and not already present
        if timezone is not None and not any(c.key == "timezone" for c in schedule.credential_values):
            schedule.credential_values.append(CredentialValues(key="timezone", value=timezone))

        # Update alias to reflect resource name (using index router prefix)
        schedule.alias = f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}{resource_name}"

    @staticmethod
    def _create_new_schedule(  # noqa: PLR0913  # one argument per schedule attribute, passed by keyword
        user_id: str,
        project_name: str,
        resource_type: str,
        resource_id: str,
        resource_name: str,
        cron_expression: str,
        is_enabled: bool,
        timezone: Optional[str] = None,
        setting_type: SettingType = SettingType.USER,
    ) -> Settings:
        """
        Create new scheduler setting.

        Args:
            user_id: ID of the user
            project_name: Name of the project
            resource_type: Type of resource
            resource_id: ID of the resource
            resource_name: Name of the resource
            cron_expression: Cron expression
            is_enabled: Whether the schedule is enabled

        Returns:
            New Settings object (not saved to database yet)
        """
        credential_values = [
            CredentialValues(key="schedule", value=cron_expression),
            CredentialValues(key="resource_type", value=RESOURCE_TYPE_DATASOURCE),
            CredentialValues(key="resource_id", value=resource_id),
            CredentialValues(key="is_enabled", value=is_enabled),
        ]
        if timezone is not None:
            credential_values.append(CredentialValues(key="timezone", value=timezone))

        new_schedule = Settings(
            user_id=user_id,
            project_name=project_name,
            alias=f"{DATASOURCE_SCHEDULE_ALIAS_PREFIX}{resource_name}",
            credential_type=CredentialTypes.SCHEDULER,
            credential_values=credential_values,
            setting_type=setting_type,
            is_global=False,
        )

        return new_schedule

    @staticmethod
    def _replace_schedules(old_schedules: list[Settings], new_schedule: Settings) -> Settings:
        """
        Apply the new schedule state to the newest old schedule in place, and delete the rest.

        Updating in place (instead of delete-and-insert) keeps the kept schedule's id, so its
        ``scheduler_runs`` history survives: that table's ``scheduler_id`` foreign key cascades on
        delete, so replacing the row used to wipe every run ever recorded for it. The cron engine
        picks up the change through ``update_date`` (see ``__updated_setting`` in
        ``triggers/bindings/cron.py``). Extra duplicates are deleted first so the alias/project/type
        update on the kept row cannot collide with them; validation is skipped for the same reason
        the delete-then-insert approach used to skip it.
        """
        kept, *extra_old_schedules = old_schedules

        with Session(Settings.get_engine()) as session:
            for old in extra_old_schedules:
                session.delete(session.merge(old))
            session.flush()
            session.commit()

        kept.setting_type = new_schedule.setting_type
        kept.project_name = new_schedule.project_name
        kept.user_id = new_schedule.user_id
        kept.alias = new_schedule.alias
        kept.credential_values = new_schedule.credential_values
        kept.update(validate=False)
        return kept

    @staticmethod
    def sync_datasource_schedule(index_info) -> Settings | None:
        """
        Make a datasource's schedule match its sharing state and project.

        Called after the datasource is persisted. If the datasource has no schedule, or exactly one that
        already has the desired type and project, nothing happens. Otherwise every index router schedule
        of the datasource (across projects and owners) is replaced by one in the desired state, keeping
        cron, timezone, enabled state and the original owner of the newest row.

        Args:
            index_info: The datasource (IndexInfo); only its id is trusted, the rest is re-read under the lock

        Returns:
            The replacement Settings, or None when nothing had to change

        Raises:
            Exception: Any storage error is logged and re-raised so the caller does not
                silently leave a wrong or orphaned schedule behind
        """
        resource_id = str(index_info.id)
        try:
            with _datasource_schedule_lock(resource_id):
                datasource = _find_persisted_datasource(resource_id)
                if not datasource:
                    return None

                schedules = SchedulerSettingsService._find_datasource_schedules(resource_id)
                if not schedules:
                    return None

                setting_type = datasource_schedule_type(datasource.project_space_visible)
                if (
                    len(schedules) == 1
                    and schedules[0].project_name == datasource.project_name
                    and schedules[0].setting_type == setting_type
                ):
                    return None

                source = schedules[0]
                new_schedule = SchedulerSettingsService._create_new_schedule(
                    user_id=source.user_id,
                    project_name=datasource.project_name,
                    resource_type=RESOURCE_TYPE_DATASOURCE,
                    resource_id=resource_id,
                    resource_name=datasource.repo_name,
                    cron_expression=source.credential("schedule"),
                    is_enabled=bool(source.credential("is_enabled")),
                    timezone=source.credential("timezone"),
                    setting_type=setting_type,
                )
                logger.info(
                    f"Syncing schedule for datasource {resource_id} to {setting_type.value}/{datasource.project_name}"
                )
                return SchedulerSettingsService._replace_schedules(schedules, new_schedule)

        except Exception as e:
            logger.error(f"Failed to sync schedule for datasource {resource_id}: {e}", exc_info=True)
            raise

    @staticmethod
    def get_scheduler_settings_for_datasources(datasource_ids: list[str]) -> dict[str, dict]:
        """
        Get cron expressions for multiple datasources from index router schedules only.

        Schedules are looked up by datasource, not by owner, so project members see the schedule
        of a datasource shared with their project. Callers are responsible for having authorised
        access to the datasources they pass in.

        Args:
            datasource_ids: List of datasource IDs

        Returns:
            Dict mapping datasource_id -> {cron_expression, timezone} for enabled schedules
        """
        schedule_map = {}
        for datasource_id in datasource_ids:
            # Newest first, so the most recently updated enabled schedule wins
            for setting in SchedulerSettingsService._find_datasource_schedules(datasource_id):
                if setting.credential("is_enabled"):
                    schedule_map[datasource_id] = {
                        "cron_expression": setting.credential("schedule"),
                        "timezone": setting.credential("timezone") or config.TIMEZONE,
                    }
                    break

        return schedule_map

    @staticmethod
    def delete_schedule(resource_id: str) -> bool:
        """
        Delete every index router schedule of a datasource, whatever its owner, type or project.

        Args:
            resource_id: ID of the resource

        Returns:
            True if at least one schedule was deleted, False if none was found
        """
        try:
            with _datasource_schedule_lock(resource_id):
                schedules = SchedulerSettingsService._find_datasource_schedules(resource_id)
                for setting in schedules:
                    setting.delete()
                    logger.info(f"Deleted schedule for datasource {resource_id}")

            if not schedules:
                logger.warning(f"No index router schedule found for datasource {resource_id}")
            return bool(schedules)

        except Exception as e:
            logger.error(f"Failed to delete schedule for datasource {resource_id}: {e}", exc_info=True)
            return False

    @staticmethod
    def delete_integrations_by_resource(resource_id: str, project_name: str, credential_type: CredentialTypes) -> int:
        """
        Delete all settings of the given credential_type linked to a specific resource.

        Args:
            resource_id: ID of the resource (datasource, assistant, or workflow)
            project_name: Name of the project the resource belongs to
            credential_type: Type of integration to delete (e.g. SCHEDULER, WEBHOOK)

        Returns:
            Number of deleted integrations

        Raises:
            Exception: Propagates any storage errors to the caller for handling
        """
        matched_settings = Settings.find_by_resource_id(project_name, credential_type, resource_id)

        deleted_count = 0
        for setting in matched_settings:
            setting.delete()
            deleted_count += 1
            logger.info(f"Deleted {credential_type.value} integration '{setting.alias}' for resource {resource_id}")

        if not deleted_count:
            logger.debug(f"No {credential_type.value} integrations found for resource {resource_id}")

        return deleted_count

    @staticmethod
    def _get_cred_value(setting, key):
        return next((cv.value for cv in (setting.credential_values or []) if cv.key == key), None)

    @staticmethod
    def _build_scheduler_item(setting, last_run=None):
        from codemie.rest_api.models.scheduler_run import (
            LastRunRef,
            ProjectRef,
            ResourceRef,
            ScheduleInfo,
            SchedulerListItem,
        )

        _gcv = SchedulerSettingsService._get_cred_value
        cron_expr = _gcv(setting, "schedule") or ""
        tz_name = _gcv(setting, "timezone") or "UTC"
        resource_type = _gcv(setting, "resource_type") or ""
        resource_id = _gcv(setting, "resource_id") or ""
        resource_name = _gcv(setting, "resource_name") or ""
        is_enabled = _gcv(setting, "is_enabled") or False

        description = cron_expr
        try:
            from get_pretty_cron import prettify_cron

            description = prettify_cron(cron_expr)
        except Exception:
            pass

        next_run_at = None
        if cron_expr:
            try:
                from zoneinfo import ZoneInfo
                from croniter import croniter
                from datetime import datetime

                tz = ZoneInfo(tz_name)
                itr = croniter(stagger_cron(resource_id, cron_expr, resource_type), datetime.now(tz))
                next_run_at = itr.get_next(datetime).isoformat()
            except Exception:
                pass

        last_run_item = None
        if last_run:
            started = last_run["started_at"]
            last_run_item = LastRunRef(
                id=last_run["id"],
                status=last_run["status"],
                startedAt=started.isoformat() if hasattr(started, "isoformat") else str(started),
            )

        return SchedulerListItem(
            id=setting.id,
            name=setting.alias or resource_name or setting.id,
            resource=ResourceRef(id=resource_id, name=resource_name, type=resource_type.capitalize()),
            project=ProjectRef(id=setting.project_name, name=setting.project_name),
            schedule=ScheduleInfo(cron=cron_expr, description=description, timezone=tz_name, nextRunAt=next_run_at),
            isEnabled=bool(is_enabled),
            scope=setting.setting_type or SettingType.USER,
            lastRun=last_run_item,
        )

    @staticmethod
    def _apply_status_filter(conditions, status):
        if status == "enabled":
            conditions.append(
                "EXISTS (SELECT 1 FROM jsonb_array_elements(s.credential_values::jsonb) cv "
                "WHERE cv->>'key' = 'is_enabled' AND (cv->>'value')::boolean = true)"
            )
        elif status == "disabled":
            conditions.append(
                "NOT EXISTS (SELECT 1 FROM jsonb_array_elements(s.credential_values::jsonb) cv "
                "WHERE cv->>'key' = 'is_enabled' AND (cv->>'value')::boolean = true)"
            )

    @staticmethod
    def _scope_predicate(owner_type: str, user) -> tuple[str, dict]:
        """SQL fragment (alias ``s``) and params for the schedulers visible in a scope.

        ``owner_type`` is ``all``, ``user`` or ``project`` (case-insensitive). User schedulers are
        always the caller's own, admins included. Project schedulers are those of administered
        projects (all projects for admin/maintainer). No user or an unknown value matches nothing.
        """
        kind = (owner_type or "").lower()
        if user is None or kind not in ("all", "user", "project"):
            return "1=0", {}

        params: dict = {"caller_id": str(user.id)}
        user_clause = "(COALESCE(s.setting_type, 'USER') = 'USER' AND s.user_id = :caller_id)"

        if user.is_admin_or_maintainer:
            project_clause = "s.setting_type = 'PROJECT'"
        else:
            admin_projects = list(user.admin_project_names)
            if admin_projects:
                project_clause = "(s.setting_type = 'PROJECT' AND s.project_name = ANY(:admin_projects))"
                params["admin_projects"] = admin_projects
            else:
                project_clause = "1=0"

        if kind == "user":
            return user_clause, {"caller_id": params["caller_id"]}
        if kind == "project":
            # text().bindparams rejects a param the SQL does not reference, so caller_id is left out
            return project_clause, {k: v for k, v in params.items() if k != "caller_id"}
        return f"({user_clause} OR {project_clause})", params

    @staticmethod
    def _apply_owner_filter(conditions, params, owner_type, user):
        if not owner_type:
            if user is not None and not user.is_admin_or_maintainer:
                conditions.append("(s.setting_type = 'PROJECT' OR s.user_id = :caller_id)")
                params["caller_id"] = str(user.id)
            return
        predicate, predicate_params = SchedulerSettingsService._scope_predicate(owner_type, user)
        conditions.append(predicate)
        params.update(predicate_params)

    @staticmethod
    def _visible_project_names(user: User) -> list[str] | None:
        """The single visibility rule: None means every project (admin/maintainer), else the member projects."""
        return None if user.is_admin_or_maintainer else list(user.project_names)

    @staticmethod
    def get_scheduler_for_run(scheduler_id: str, user: User) -> Settings | None:
        """Return the SCHEDULER setting if the caller may run it now, else None.

        Visible is not the same as runnable: a run executes under the owner's identity, so a personal
        scheduler is owner-only (admins included), while a project scheduler follows the list
        visibility (`_visible_project_names`). The denial stays an indistinguishable 404.
        """
        setting = Settings.find_by_id(scheduler_id)
        if setting is None or setting.credential_type != CredentialTypes.SCHEDULER:
            return None
        if setting.setting_type == SettingType.USER:
            return setting if UserSetting(setting).is_owned_by(user) else None
        if user.is_admin_or_maintainer or ProjectSetting(setting).is_shared_with(user):
            return setting
        return None

    @staticmethod
    def _apply_membership_scope(conditions, params, owner_type, user):
        # all/project views are constrained by the administered-project set instead of membership: User grants
        # access to an administered project without membership (is_application_admin, has_access_to_application)
        # The user view is the caller's own rows, so it must not depend on current membership either.
        scope_view = (owner_type or "").lower() in ("all", "user", "project")
        if user is None or scope_view:
            return
        project_names = SchedulerSettingsService._visible_project_names(user)
        if project_names is None:
            return
        if not project_names:
            conditions.append("1=0")
            return
        conditions.append("s.project_name = ANY(:project_names)")
        params["project_names"] = project_names

    @staticmethod
    def _apply_resource_filters(conditions, params, resource_type, resource_ids, search):
        resource_ids = [v for v in (resource_ids or []) if v and v.strip()]
        if resource_type:
            conditions.append(
                "EXISTS (SELECT 1 FROM jsonb_array_elements(s.credential_values::jsonb) cv "
                "WHERE cv->>'key' = 'resource_type' AND lower(cv->>'value') = lower(:resource_type))"
            )
            params["resource_type"] = resource_type
        if resource_ids:
            conditions.append(
                "EXISTS (SELECT 1 FROM jsonb_array_elements(s.credential_values::jsonb) cv "
                "WHERE cv->>'key' = 'resource_id' AND cv->>'value' = ANY(:resource_ids))"
            )
            params["resource_ids"] = resource_ids
        if search:
            conditions.append(
                "(s.alias ILIKE :search OR EXISTS ("
                "SELECT 1 FROM jsonb_array_elements(s.credential_values::jsonb) cv "
                "WHERE cv->>'key' = 'resource_name' AND cv->>'value' ILIKE :search))"
            )
            params["search"] = f"%{search}%"

    @staticmethod
    def _build_list_filters(
        project_ids, resource_type, resource_ids, search, status, last_run_status, owner_type=None, user=None
    ):
        conditions = ["s.credential_type = 'SCHEDULER'"]
        params: dict = {}

        SchedulerSettingsService._apply_membership_scope(conditions, params, owner_type, user)

        project_ids = [v for v in (project_ids or []) if v and v.strip()]
        if project_ids:
            conditions.append("s.project_name = ANY(:project_ids)")
            params["project_ids"] = project_ids

        SchedulerSettingsService._apply_resource_filters(conditions, params, resource_type, resource_ids, search)
        SchedulerSettingsService._apply_status_filter(conditions, status)

        if last_run_status == "never":
            conditions.append("lr.id IS NULL")
        elif last_run_status:
            conditions.append("lr.status = :last_run_status")
            params["last_run_status"] = last_run_status

        SchedulerSettingsService._apply_owner_filter(conditions, params, owner_type, user)

        return conditions, params

    @staticmethod
    def list_schedulers(
        page=0,
        per_page=10,
        search=None,
        resource_type=None,
        project_ids=None,
        resource_ids=None,
        status=None,
        last_run_status=None,
        owner_type=None,
        user=None,
    ):
        import math

        from sqlalchemy import text
        from sqlmodel import Session, select

        from codemie.rest_api.models.base import PaginationData
        from codemie.rest_api.models.scheduler_run import SchedulersPaginatedResponse

        conditions, params = SchedulerSettingsService._build_list_filters(
            project_ids, resource_type, resource_ids, search, status, last_run_status, owner_type, user=user
        )

        last_run_join = (
            "LEFT JOIN LATERAL ("
            "  SELECT id, status, started_at FROM codemie.scheduler_runs"
            "  WHERE scheduler_id = s.id"
            "  ORDER BY started_at DESC LIMIT 1"
            ") lr ON true"
        )

        where = "WHERE " + " AND ".join(conditions)
        row_params = {**params, "limit": per_page, "offset": page * per_page}

        count_sql = text(f"SELECT COUNT(*) FROM codemie.settings s {last_run_join} {where}")
        rows_sql = text(
            f"SELECT s.id, lr.id AS lr_id, lr.status AS lr_status, lr.started_at AS lr_started_at "
            f"FROM codemie.settings s {last_run_join} {where} "
            f"ORDER BY s.id LIMIT :limit OFFSET :offset"
        )

        with Settings.get_engine().connect() as conn:
            total = conn.execute(count_sql.bindparams(**params)).scalar_one()
            rows = conn.execute(rows_sql.bindparams(**row_params)).mappings().all()

        ids = [row["id"] for row in rows]
        if ids:
            with Session(Settings.get_engine()) as sess:
                settings_list = sess.exec(select(Settings).where(Settings.id.in_(ids))).all()
            settings_map = {s.id: s for s in settings_list}
        else:
            settings_map = {}

        items = []
        for row in rows:
            setting = settings_map.get(row["id"])
            if setting is None:
                continue
            last_run = None
            if row.get("lr_id"):
                last_run = {"id": row["lr_id"], "status": row["lr_status"], "started_at": row["lr_started_at"]}
            items.append(SchedulerSettingsService._build_scheduler_item(setting, last_run))

        total_int = int(total)
        return SchedulersPaginatedResponse(
            items=items,
            pagination=PaginationData(
                page=page,
                per_page=per_page,
                total=total_int,
                pages=math.ceil(total_int / per_page) if per_page else 0,
            ),
        )

    _filter_options_cache: dict = {}
    _FILTER_OPTIONS_TTL = 60  # seconds

    @staticmethod
    def _fetch_all_scheduler_settings(user=None, owner_type=None):
        """Return Settings with credential_type = SCHEDULER, scoped to user's projects for non-admins.

        With ``owner_type`` set, only schedulers visible in that scope (see ``_scope_predicate``) are returned.
        """
        from sqlmodel import Session, select

        if owner_type:
            predicate, params = SchedulerSettingsService._scope_predicate(owner_type, user)
            # predicate is built from constant clauses; values go through bind params
            id_sql = text(
                f"SELECT s.id FROM codemie.settings s WHERE s.credential_type = 'SCHEDULER' AND {predicate}"  # noqa: S608
            )
            with Settings.get_engine().connect() as conn:
                ids = [row[0] for row in conn.execute(id_sql.bindparams(**params)).all()]
            if not ids:
                return []
            with Session(Settings.get_engine()) as session:
                return session.exec(select(Settings).where(Settings.id.in_(ids))).all()

        with Session(Settings.get_engine()) as session:
            query = select(Settings).where(Settings.credential_type == CredentialTypes.SCHEDULER.value.upper())
            if user is not None and not user.is_admin_or_maintainer:
                project_names = list(user.project_names)
                if not project_names:
                    return []
                query = query.where(Settings.project_name.in_(project_names))
            return session.exec(query).all()

    @staticmethod
    def _fetch_datasource_names(ids: list[str]) -> dict[str, str]:
        try:
            from codemie.rest_api.models.index import IndexInfo

            return {ds.id: ds.repo_name for ds in IndexInfo.get_by_ids(ids)}
        except Exception:
            return {}

    @staticmethod
    def _fetch_assistant_names(ids: list[str], user) -> dict[str, str]:
        try:
            from codemie.rest_api.models.assistant import Assistant

            if user is not None:
                items = Assistant.get_by_ids(user, ids)
            else:
                items = Assistant.get_by_ids_no_permission_check(ids)
            return {a.id: a.name for a in items}
        except Exception:
            return {}

    @staticmethod
    def _fetch_workflow_names(ids: list[str]) -> dict[str, str]:
        try:
            from codemie.core.workflow_models.workflow_config import WorkflowConfig

            return {wf.id: wf.name for wf in WorkflowConfig.get_by_ids(ids)}
        except Exception:
            return {}

    @staticmethod
    def _build_resource_name_map(settings, user=None) -> dict[str, str]:
        """Batch-fetch canonical resource names by type to avoid N+1 lookups."""
        from collections import defaultdict

        ids_by_type: dict[str, list[str]] = defaultdict(list)
        _gcv = SchedulerSettingsService._get_cred_value

        for setting in settings:
            rid = _gcv(setting, "resource_id") or ""
            rtype = (_gcv(setting, "resource_type") or "").lower()
            if rid and rtype:
                ids_by_type[rtype].append(rid)

        _svc = SchedulerSettingsService
        name_map: dict[str, str] = {}
        name_map.update(_svc._fetch_datasource_names(list(set(ids_by_type.get("datasource", [])))))
        name_map.update(_svc._fetch_assistant_names(list(set(ids_by_type.get("assistant", []))), user))
        name_map.update(_svc._fetch_workflow_names(list(set(ids_by_type.get("workflow", [])))))
        return name_map

    @staticmethod
    def _filter_options_cache_key(user, owner_type: str | None):
        if owner_type:
            return (
                owner_type.lower(),
                str(user.id) if user is not None else None,
                bool(user is not None and user.is_admin_or_maintainer),
                frozenset(user.admin_project_names) if user is not None else frozenset(),
            )
        return "admin" if (user is None or user.is_admin_or_maintainer) else frozenset(user.project_names)

    @staticmethod
    def _collect_filter_options(settings, resource_name_map: dict[str, str]):
        from codemie.rest_api.models.scheduler_run import ProjectRef, ResourceRef, SchedulerFilterOptions

        _gcv = SchedulerSettingsService._get_cred_value
        seen_resources: dict[str, ResourceRef] = {}
        seen_projects: dict[str, ProjectRef] = {}

        for setting in settings:
            resource_id = _gcv(setting, "resource_id") or ""
            resource_type = (_gcv(setting, "resource_type") or "").capitalize()
            project_id = setting.project_name or ""

            # Canonical name from the resource model; fall back to stored credential then alias
            resource_name = resource_name_map.get(resource_id) or _gcv(setting, "resource_name") or ""

            if resource_id and resource_name and resource_id not in seen_resources:
                seen_resources[resource_id] = ResourceRef(id=resource_id, name=resource_name, type=resource_type)
            if project_id and project_id not in seen_projects:
                seen_projects[project_id] = ProjectRef(id=project_id, name=project_id)

        resources = sorted(seen_resources.values(), key=lambda r: r.name.lower())
        projects = sorted(seen_projects.values(), key=lambda p: p.name.lower())
        return SchedulerFilterOptions(resources=resources, projects=projects)

    @staticmethod
    def get_filter_options(user=None, owner_type: str | None = None):
        """Return unique resources and projects that have at least one scheduler, sorted by name.

        With ``owner_type`` set, options come only from schedulers visible in that scope.
        """
        import time

        now = time.monotonic()
        cache_key = SchedulerSettingsService._filter_options_cache_key(user, owner_type)
        cached = SchedulerSettingsService._filter_options_cache.get(cache_key, {})
        if cached.get("expires_at", 0) > now:
            return cached["value"]

        scope_kwargs = {"owner_type": owner_type} if owner_type else {}
        settings = SchedulerSettingsService._fetch_all_scheduler_settings(user=user, **scope_kwargs)
        resource_name_map = SchedulerSettingsService._build_resource_name_map(settings, user=user)
        result = SchedulerSettingsService._collect_filter_options(settings, resource_name_map)
        SchedulerSettingsService._filter_options_cache[cache_key] = {
            "value": result,
            "expires_at": now + SchedulerSettingsService._FILTER_OPTIONS_TTL,
        }
        return result

    @staticmethod
    def _ensure_can_write(setting, user) -> None:
        from codemie.core.ability import Ability, Action
        from codemie.rest_api.models.settings import ProjectSetting, UserSetting
        from codemie.rest_api.routers.utils import raise_forbidden

        if user.is_admin_or_maintainer:
            return
        wrapper = ProjectSetting if (setting.setting_type or SettingType.USER) == SettingType.PROJECT else UserSetting
        if not Ability(user).can(Action.WRITE, wrapper(setting)):
            raise_forbidden("update")

    @staticmethod
    def patch_is_enabled(scheduler_id: str, is_enabled: bool, user):
        from codemie.rest_api.routers.utils import raise_not_found

        setting = Settings.find_by_id(scheduler_id)
        if setting is None:
            raise_not_found(scheduler_id, "Scheduler")

        credential_type = getattr(setting.credential_type, "value", setting.credential_type)
        if str(credential_type).upper() != CredentialTypes.SCHEDULER.value.upper():
            raise_not_found(scheduler_id, "Scheduler")

        SchedulerSettingsService._ensure_can_write(setting, user)

        for cv in setting.credential_values or []:
            if cv.key == "is_enabled":
                cv.value = is_enabled
                break
        else:
            setting.credential_values.append(CredentialValues(key="is_enabled", value=is_enabled))

        flag_modified(setting, "credential_values")
        setting.update()
        return SchedulerSettingsService._build_scheduler_item(setting)


def validate_cron_expression(cron_expr: str | None) -> None:
    """
    Validate cron expression using croniter.

    Ensures the schedule runs at most once per hour (minimum hourly frequency).
    Empty strings are allowed (they signal schedule deletion).

    Args:
        cron_expr: Cron expression to validate (e.g., "0 2 * * *"), None, or empty string to delete

    Raises:
        ExtendedHTTPException: If cron expression is invalid or runs more frequently than hourly
    """
    if cron_expr is None or (isinstance(cron_expr, str) and not cron_expr.strip()):
        return

    if not isinstance(cron_expr, str):
        raise ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message="Cron expression must be a string",
            details=f"Invalid cron expression type: {type(cron_expr)}",
            help="Please provide a valid cron expression.",
        )

    try:
        # Validate cron expression format
        cron = croniter(cron_expr)
    except (ValueError, KeyError) as e:
        raise ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message=f"{INVALID_CRON_EXPRESSION_MESSAGE}: {cron_expr}",
            details=str(e),
            help="Use standard cron format: 'minute hour day month day_of_week' (e.g., '0 2 * * *' for 2 AM daily)",
        ) from e

    # Validate against APScheduler's CronTrigger — catches constraints croniter
    # does not enforce (e.g. day_of_week > 6)
    try:
        minute, hour, day_of_month, month, day_of_week = cron_expr.split()
        CronTrigger(minute=minute, hour=hour, day=day_of_month, month=month, day_of_week=day_of_week)
    except ValueError as e:
        raise ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message=f"{INVALID_CRON_EXPRESSION_MESSAGE}: {cron_expr}",
            details=str(e),
            help="Use standard cron format: 'minute hour day month day_of_week' (e.g., '0 2 * * *' for 2 AM daily)",
        ) from e

    # Check minimum frequency (must not run more than once per hour)
    _validate_minimum_hourly_frequency(cron_expr, cron)


def _validate_minimum_hourly_frequency(cron_expr: str, cron: croniter) -> None:
    """
    Validate that cron expression runs at most once per hour.

    Args:
        cron_expr: Original cron expression string
        cron: Initialized croniter instance

    Raises:
        ExtendedHTTPException: If schedule runs more frequently than hourly
    """
    # Get next two execution times
    base_time = datetime.now(timezone.utc)
    cron_check = croniter(cron_expr, base_time)

    first_run = cron_check.get_next(datetime)
    second_run = cron_check.get_next(datetime)

    # Calculate difference in seconds
    time_diff = (second_run - first_run).total_seconds()

    # Must be at least 1 hour (3600 seconds) between runs
    if time_diff < 3600:
        minutes_between = int(time_diff / 60)
        raise ExtendedHTTPException(
            code=status.HTTP_400_BAD_REQUEST,
            message=f"Cron expression runs too frequently: every {minutes_between} minute(s)",
            details=f"Schedule must run at most once per hour. Current schedule: '{cron_expr}'",
            help=(
                "Please use a schedule that runs hourly or less frequently "
                "(e.g., '0 * * * *' for hourly, '0 */2 * * *' for every 2 hours, '0 0 * * *' for daily)"
            ),
        )


def validate_timezone_string(timezone_str: Optional[str]) -> None:
    if timezone_str is None:
        return
    try:
        ZoneInfo(timezone_str)
    except (KeyError, ValueError):
        raise ExtendedHTTPException(
            code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            message="Invalid timezone",
            details=f"'{timezone_str}' is not a recognised IANA timezone name.",
            help="Provide an IANA timezone name such as 'Europe/Warsaw', 'America/New_York', or 'UTC'.",
        )
