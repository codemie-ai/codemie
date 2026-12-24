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

import re
from types import SimpleNamespace
from typing import Any, Final
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from codemie.clients.postgres import get_session
from codemie.configs.customer_config import customer_config
from codemie.configs.logger import logger
from codemie.core.exceptions import ExtendedHTTPException, ModelNotSelectableError
from codemie.core.models import Application
from codemie.repository.application_repository import application_repository
from codemie.repository.budget_repository import budget_repository
from codemie.repository.cost_center_repository import cost_center_repository
from codemie.repository.project_budget_repository import project_budget_group_repository
from codemie.repository.user_project_repository import user_project_repository
from codemie.service.activity.activity_attributes import build_change_attributes
from codemie.service.activity.activity_models import (
    ActivityDomain,
    ActivityEntityType,
    ActivityEventCreate,
    ProjectManagementEvent,
)
from codemie.service.activity.activity_repository import activity_event_repository
from codemie.service.budget.feature_gate import ensure_budget_management_enabled
from codemie.repository.user_repository import user_repository
from codemie.service.user.active_user import require_active_user
from codemie.rest_api.models.settings import Settings
from codemie.rest_api.security.user import User
from codemie.service.cost_center_service import cost_center_service
from codemie.service.project import cli_analytics_policy
from codemie.service.settings.settings import SettingsService
from codemie.service.project.project_assignment_service import ProjectAssignmentService
from codemie.service.project.repository_registration_service import RepositoryRegistrationRepository
from codemie.service.user.authentication_service import invalidate_user_from_cache
from codemie.service.llm_service.llm_service import llm_service

_PROJECT_AUDIT_FIELDS: Final[tuple[str, ...]] = (
    "name",
    "display_name",
    "description",
    "cost_center_id",
    "chargeback_enabled",
    "chargeback_attribution",
    "cli_analytics_enabled",
)
_PROJECT_AUDIT_VALUE_FIELDS: Final[frozenset[str]] = frozenset(
    {*_PROJECT_AUDIT_FIELDS, "enforce_member_spend_limits"} - {"description"}
)
_PROJECT_AUDIT_NAME_ONLY_FIELDS: Final[frozenset[str]] = frozenset({"description"})


def _project_audit_snapshot(project: Application) -> dict[str, object]:
    return {field: getattr(project, field, None) for field in _PROJECT_AUDIT_FIELDS}


def _is_valid_model_identifier(model_id: str) -> bool:
    """Check if a model identifier has valid format.

    Valid format: alphanumeric characters, hyphens, underscores, dots, colons, and "@".
    Examples: "gpt-4", "claude-3-opus", "model_v2", "azure:gpt-4", "local.model",
    "claude-opus-4-5@20251101" (Vertex AI version suffix)
    """
    pattern = re.compile(r"^[a-zA-Z0-9._:@-]+$")
    return pattern.match(model_id) is not None


class ProjectService:
    """Service for shared project creation business rules."""

    MIN_PROJECT_NAME_LENGTH: Final[int] = 3
    MAX_PROJECT_NAME_LENGTH: Final[int] = 100
    MAX_PROJECT_DESCRIPTION_LENGTH: Final[int] = 500
    MAX_DISPLAY_NAME_LENGTH: Final[int] = 150
    VALID_CHARGEBACK_ATTRIBUTIONS: Final[frozenset[str]] = frozenset({"project", "cost_center"})
    PROJECT_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
    RESERVED_PROJECT_NAMES: Final[set[str]] = {
        "admin",
        "system",
        "root",
        "api",
        "null",
        "undefined",
        "default",
        "test",
        "demo",
    }

    ERRORS: Final = SimpleNamespace(
        # Access / auth
        ACCESS_DENIED="Access denied",
        ACCOUNT_DEACTIVATED="Account is deactivated",
        # Project lookup
        PROJECT_NOT_FOUND="Project not found",
        # Name validation
        NAME_TOO_SHORT="Project name must be at least 3 characters",
        NAME_TOO_LONG="Project name cannot exceed 100 characters",
        NAME_INVALID=(
            "Invalid project name. Must be 3-100 lowercase alphanumeric characters (underscore/hyphen allowed), "
            "cannot contain uppercase letters, cannot start with special character, "
            "and cannot use reserved names (admin, system, root, api, null, undefined, default, test, demo)"
        ),
        NAME_RESERVED_TEMPLATE="Project name '{name}' is reserved and cannot be used",
        NAME_ASSIGNED_USERS="Project name cannot be changed while users are assigned to it",
        # Description validation
        DESC_REQUIRED="Project description is required",
        DESC_TOO_LONG="Project description cannot exceed 500 characters",
        # Display name validation
        DISPLAY_NAME_TOO_LONG="Project display name cannot exceed 150 characters",
        # Project limits
        LIMIT_REACHED=(
            "Project creation limit reached ({count}/{limit}). Contact administrator to increase your limit."
        ),
        LIMIT_GRANDFATHERED=(
            "Project creation limit reached ({count}/{limit}). Delete {excess} or more projects to create new ones."
        ),
        LIMIT_INVALID_CONFIG="Invalid project limit configuration. Contact administrator.",
        # Project operations
        HAS_RESOURCES=(
            "Project '{name}' cannot be {action} because it has assigned resources. "
            "Remove all assistants, workflows, skills, datasources, integrations, budgets, "
            "hosted applications, and guardrails first."
        ),
        HAS_ASSIGNED_USERS=(
            "Project '{name}' cannot be deleted because it has assigned users. Remove all users first."
        ),
        PERSONAL_DELETE="Cannot delete a personal project",
        PERSONAL_UPDATE="Cannot update a personal project",
        PERSONAL_CLI_ANALYTICS="CLI analytics cannot be enabled for a personal project",
        # Chargeback validation
        CHARGEBACK_ATTRIBUTION_INVALID="chargeback_attribution must be one of: 'project', 'cost_center'",
        CHARGEBACK_ATTRIBUTION_NO_COST_CENTER="Cost center attribution requires a linked, active cost center",
        # Allowed models validation
        ALLOWED_MODELS_EMPTY="At least one chat model is required in allowed_models",
        ALLOWED_MODELS_NO_WEB_MODEL=(
            "At least one model available on the web is required in allowed_models; "
            "CLI-only models cannot be the project default"
        ),
        DEFAULT_MODEL_CLI_ONLY="default_model must be available on the web; CLI-only models cannot be the default",
        ALLOWED_MODELS_INVALID_MODEL="Invalid model identifier in allowed_models: {model}",
        ALLOWED_MODELS_UNAUTHORIZED="Only project admins and maintainers can update allowed models",
        DEFAULT_MODEL_REQUIRED_WITH_ALLOWED_MODELS="default_model is required when allowed_models is set",
        DEFAULT_MODEL_NOT_AVAILABLE="default_model is not an available chat model: {model}",
        NO_AVAILABLE_DEFAULT_MODEL="No enabled web-available model exists to use as the project default",
        ALLOWED_MODEL_DISABLED=(
            "Model '{model}' is disabled and cannot be added to allowed_models; choose an available model"
        ),
        DEFAULT_MODEL_DISABLED="default_model '{model}' is disabled; choose an available default model",
    )

    @classmethod
    def create_shared_project(
        cls,
        user: User,
        project_name: str,
        description: str | None = None,
        display_name: str | None = None,
        cost_center_id: UUID | None = None,
        cli_analytics_enabled: bool | None = None,
    ) -> Application:
        """Create a shared project and grant creator project-admin membership."""
        cls._require_cli_analytics_write(user, cli_analytics_enabled)
        validated_name = cls.validate_shared_project_name(project_name)
        validated_description = cls._validate_project_description(description) if description is not None else None
        validated_display_name = cls._validate_display_name(display_name) if display_name is not None else None

        with get_session() as session:
            cls._enforce_project_limit(session, user)

            try:
                project = cls.create_shared_project_in_session(
                    session,
                    actor=user,
                    name=validated_name,
                    cost_center_id=cost_center_id,
                    display_name=validated_display_name,
                    description=validated_description,
                    cli_analytics_enabled=cli_analytics_enabled,
                )
                user_project_repository.add_project(
                    session=session,
                    user_id=user.id,
                    project_name=validated_name,
                    is_project_admin=True,
                )
                session.expunge(project)  # Expunge before commit to preserve loaded attributes for the caller
                session.commit()
                invalidate_user_from_cache(user.id)
                # The request User is a snapshot taken before the grant above; reflect it so the
                # create response applies the viewer rule to the creator's real rights (no global write).
                if validated_name not in user.admin_project_names:
                    user.admin_project_names = [*user.admin_project_names, validated_name]
                if validated_name not in user.project_names:
                    user.project_names = [*user.project_names, validated_name]
                logger.info(f"project_created: project={validated_name!r}, by={user.id}, domain=project_management")
                return project
            except IntegrityError as e:
                session.rollback()
                existing_after_error = application_repository.get_by_name_case_insensitive(session, validated_name)
                existing_name = existing_after_error.name if existing_after_error else validated_name
                raise ExtendedHTTPException(
                    code=409,
                    message=cls._duplicate_project_message(existing_name),
                ) from e

    @classmethod
    def create_shared_project_in_session(
        cls,
        session: Session,
        *,
        actor: User,
        name: str,
        cost_center_id: UUID | None = None,
        display_name: str | None = None,
        description: str | None = None,
        cli_analytics_enabled: bool | None = None,
    ) -> Application:
        """Create a shared project inside the caller's transaction; caller must authorize.

        Adds no creator membership, skips the project limit, and does not commit, expunge or
        invalidate caches. IntegrityError from a concurrent duplicate propagates to the caller.
        """
        validated_name = cls.validate_shared_project_name(name)
        cost_center = cost_center_service.ensure_exists_for_project(session, cost_center_id)

        existing = application_repository.get_by_name_case_insensitive(session, validated_name)
        if existing:
            raise ExtendedHTTPException(
                code=409,
                message=cls._duplicate_project_message(existing.name),
            )

        create_kwargs = {
            "session": session,
            "name": validated_name,
            "display_name": display_name,
            "description": description,
            "project_type": Application.ProjectType.SHARED,
            "created_by": actor.id,
        }
        if cost_center:
            create_kwargs["cost_center_id"] = cost_center.id
        if cli_analytics_enabled is not None:
            create_kwargs["cli_analytics_enabled"] = cli_analytics_enabled
        project = application_repository.create(**create_kwargs)

        # Initialize project-level model availability + default model so the UI shows a checked "DEFAULT"
        # radio on first open. allowed_models stays NULL: every model and router is allowed, including
        # ones added to the platform later, and only the default is stored. It comes from the
        # web-available models, since web chat starts on it. It is for every member, so the creator's own
        # cohort limit does not apply.
        models = llm_service.get_allowed_chat_models(actor, include_all=True, apply_cohort_limit=False)
        deployment_names = [m.deployment_name for m in models]
        validated_models = cls.validate_allowed_models(deployment_names)
        cls.ensure_chat_model_allowed(validated_models)
        project.allowed_models = None
        default_model = next(
            (
                m.deployment_name
                for m in models
                if m.forbidden_for_web is not True and not cls._is_disabled_model(m.deployment_name)
            ),
            None,
        )
        if default_model is None:
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.NO_AVAILABLE_DEFAULT_MODEL)
        project.default_model = default_model

        activity_event_repository.insert(
            ActivityEventCreate(
                domain=ActivityDomain.PROJECT_MANAGEMENT,
                event_type=ProjectManagementEvent.PROJECT_CREATED,
                entity_type=ActivityEntityType.PROJECT,
                entity_id=validated_name,
                entity_label=display_name or validated_name,
                actor_id=actor.id,
                project_name=validated_name,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
            ),
            session,
        )
        return project

    @classmethod
    def link_cost_center_in_session(
        cls,
        session: Session,
        *,
        actor: User,
        project: Application,
        cost_center_id: UUID,
    ) -> UUID | None:
        """Link a cost center only while the project has no active one, inside the caller's transaction.

        Does not commit; caller must authorize and validate the cost center. Returns the link actually
        stored, which is another caller's when a concurrent link got there first.
        """
        linked = application_repository.set_cost_center_if_unset(session, project.id, cost_center_id)
        session.refresh(project)
        if linked:
            activity_event_repository.insert(
                ActivityEventCreate(
                    domain=ActivityDomain.PROJECT_MANAGEMENT,
                    event_type=ProjectManagementEvent.PROJECT_UPDATED,
                    entity_type=ActivityEntityType.PROJECT,
                    entity_id=project.name,
                    entity_label=project.display_name or project.name,
                    actor_id=actor.id,
                    project_name=project.name,
                    actor_email=actor.email,
                    actor_display_name=actor.name or None,
                ),
                session,
            )
        return project.cost_center_id

    @classmethod
    def update_project(
        cls,
        user: User,
        project_name: str,
        *,
        name: str | None = None,
        display_name: str | None = None,
        clear_display_name: bool = False,
        description: str | None = None,
        clear_description: bool = False,
        cost_center_id: UUID | None = None,
        clear_cost_center: bool = False,
        enforce_member_spend_limits: bool | None = None,
        chargeback_enabled: bool | None = None,
        chargeback_attribution: str | None = None,
        cli_analytics_enabled: bool | None = None,
    ) -> Application:
        cls._require_cli_analytics_write(user, cli_analytics_enabled)
        with get_session() as session:
            project = cls._get_project_for_update(session, user, project_name)
            if cli_analytics_enabled and project.project_type == Application.ProjectType.PERSONAL:
                raise ExtendedHTTPException(code=400, message=cls.ERRORS.PERSONAL_CLI_ANALYTICS)

            cls._require_chargeback_feature(chargeback_enabled, chargeback_attribution)

            # The edit form resends the stored value on every save, so only a change is a Budget Management action.
            if enforce_member_spend_limits is not None and (
                enforce_member_spend_limits != SettingsService.get_enforce_member_spend_limits(project.name)
            ):
                ensure_budget_management_enabled()

            validated_name = cls._resolve_updated_name(session, project_name, name)
            resolved_description, resolved_clear_description = cls._resolve_updated_description(
                description, clear_description
            )
            resolved_display_name = cls._resolve_updated_display_name(project, display_name, clear_display_name)
            resolved_cost_center_id = cls._resolve_updated_cost_center_id(
                session, project, cost_center_id, clear_cost_center
            )
            if chargeback_attribution is not None or cost_center_id is not None or clear_cost_center:
                effective_chargeback_attribution = (
                    chargeback_attribution if chargeback_attribution is not None else project.chargeback_attribution
                )
                cls._validate_chargeback_attribution(session, effective_chargeback_attribution, resolved_cost_center_id)

            previous_fields = _project_audit_snapshot(project)
            if enforce_member_spend_limits is not None:
                previous_fields["enforce_member_spend_limits"] = SettingsService.get_enforce_member_spend_limits(
                    project.name
                )
            if validated_name is not None and validated_name != project.name:
                # Registrations are keyed by project name: they move with it, in this transaction.
                cls._lock_project_or_404(session, project.name)
                cls._check_has_no_resources(session, project.name, "renamed", integrations_block=True)
                RepositoryRegistrationRepository.rename_project(session, project.name, validated_name)
                SettingsService.rename_member_spend_limit_setting(session, project.name, validated_name)
            project = application_repository.update_project(
                session,
                project,
                name=validated_name,
                display_name=resolved_display_name,
                description=resolved_description,
                clear_description=resolved_clear_description,
                cost_center_id=resolved_cost_center_id,
                chargeback_enabled=chargeback_enabled,
                chargeback_attribution=chargeback_attribution,
                cli_analytics_enabled=cli_analytics_enabled,
            )
            if enforce_member_spend_limits is not None:
                SettingsService.set_enforce_member_spend_limits(
                    session,
                    project.name,
                    enforce_member_spend_limits,
                )
            new_fields = _project_audit_snapshot(project)
            if enforce_member_spend_limits is not None:
                new_fields["enforce_member_spend_limits"] = enforce_member_spend_limits
            change_attributes = build_change_attributes(
                previous_fields,
                new_fields,
                value_fields=_PROJECT_AUDIT_VALUE_FIELDS,
                name_only_fields=_PROJECT_AUDIT_NAME_ONLY_FIELDS,
            )
            cls._record_project_update_activity(session, user, project, resolved_display_name, change_attributes)
            session.commit()
            session.refresh(project)
            logger.info(
                f"project_updated: project={project.name!r}, by={user.id}, "
                f"updated_fields={change_attributes['updated_fields']}, domain=project_management"
            )
            cls._resync_member_allocations_if_needed(project.name, enforce_member_spend_limits)
            return project

    @classmethod
    def update_project_ownership(cls, user: User, project_name: str, new_owner_id: str) -> Application:
        """Reassign a project's ownership to another existing platform user."""
        with get_session() as session:
            project = application_repository.get_by_name(session, project_name)
            if not project or project.deleted_at is not None:
                raise ExtendedHTTPException(code=404, message=cls.ERRORS.PROJECT_NOT_FOUND)

            if project.project_type == Application.ProjectType.PERSONAL:
                logger.warning(
                    f"personal_project_ownership_change_blocked: user_id={user.id}, project={project_name!r}"
                )
                raise ExtendedHTTPException(code=403, message=cls.ERRORS.PERSONAL_UPDATE)

            new_owner = require_active_user(session, new_owner_id, user_repository)

            previous_owner_id = project.created_by
            previous_owner = user_repository.get_by_id(session, previous_owner_id) if previous_owner_id else None
            previous_owner_username = previous_owner.username if previous_owner else previous_owner_id

            project = application_repository.update_project(
                session,
                project,
                display_name=project.display_name,
                cost_center_id=project.cost_center_id,
                created_by=new_owner_id,
            )

            if not user_project_repository.get_by_user_and_project(session, new_owner_id, project.name):
                user_project_repository.add_project(
                    session=session,
                    user_id=new_owner_id,
                    project_name=project.name,
                    is_project_admin=True,
                )

            activity_event_repository.insert(
                ActivityEventCreate(
                    domain=ActivityDomain.PROJECT_MANAGEMENT,
                    event_type=ProjectManagementEvent.PROJECT_OWNERSHIP_CHANGED,
                    entity_type=ActivityEntityType.PROJECT,
                    entity_id=project.name,
                    entity_label=project.display_name or project.name,
                    actor_id=user.id,
                    project_name=project.name,
                    actor_email=user.email,
                    actor_display_name=user.name or None,
                    attributes={
                        "previous_owner_username": previous_owner_username,
                        "new_owner_username": new_owner.username,
                    },
                ),
                session,
            )
            session.commit()
            session.refresh(project)

            if previous_owner_id:
                invalidate_user_from_cache(previous_owner_id)
            invalidate_user_from_cache(new_owner_id)

            logger.info(
                f"project_ownership_changed: project={project.name!r}, "
                f"new_owner={new_owner_id}, by={user.id}, domain=project_management"
            )
            return project

    @staticmethod
    def _record_project_update_activity(
        session: Session,
        user: User,
        project: Application,
        resolved_display_name: str | None,
        change_attributes: dict[str, Any],
    ) -> None:
        """Append PROJECT_UPDATED, plus a Budget-category event when spend enforcement changed."""
        if change_attributes["updated_fields"]:
            activity_event_repository.insert(
                ActivityEventCreate(
                    domain=ActivityDomain.PROJECT_MANAGEMENT,
                    event_type=ProjectManagementEvent.PROJECT_UPDATED,
                    entity_type=ActivityEntityType.PROJECT,
                    entity_id=project.name,
                    entity_label=resolved_display_name or project.name,
                    actor_id=user.id,
                    project_name=project.name,
                    actor_email=user.email,
                    actor_display_name=user.name or None,
                    attributes=change_attributes,
                ),
                session,
            )
            if "enforce_member_spend_limits" in change_attributes["updated_fields"]:
                # A distinct Budget-category event, so a spend-enforcement flip is findable without opening
                # every project.updated row.
                activity_event_repository.insert(
                    ActivityEventCreate(
                        domain=ActivityDomain.PROJECT_MANAGEMENT,
                        event_type=ProjectManagementEvent.MEMBER_SPEND_ENFORCEMENT_UPDATED,
                        entity_type=ActivityEntityType.PROJECT,
                        entity_id=project.name,
                        entity_label=resolved_display_name or project.name,
                        actor_id=user.id,
                        project_name=project.name,
                        actor_email=user.email,
                        actor_display_name=user.name or None,
                        attributes={
                            key: change_attributes[key]
                            for key in (
                                "previous_enforce_member_spend_limits",
                                "new_enforce_member_spend_limits",
                            )
                        },
                    ),
                    session,
                )

    @staticmethod
    def _require_cli_analytics_write(user: User, cli_analytics_enabled: bool | None) -> None:
        """Defence in depth behind the router guard: only global admins/maintainers may set the flag."""
        if cli_analytics_enabled is not None:
            cli_analytics_policy.require_write(user, {cli_analytics_policy.FIELD})

    @staticmethod
    def _require_chargeback_feature(chargeback_enabled: bool | None, chargeback_attribution: str | None) -> None:
        if (
            chargeback_enabled is not None or chargeback_attribution is not None
        ) and not customer_config.is_feature_enabled("projectChargeback"):
            raise ExtendedHTTPException(
                code=403,
                message="Feature not available",
                details="Project chargeback configuration is not enabled for this customer.",
            )

    @classmethod
    def _get_project_for_update(cls, session: Session, user: User, project_name: str) -> Application:
        project = application_repository.get_by_name(session, project_name)
        if not project or project.deleted_at is not None:
            raise ExtendedHTTPException(code=404, message=cls.ERRORS.PROJECT_NOT_FOUND)

        is_project_admin = user_project_repository.is_admin(session, user.id, project_name)
        if not user.is_admin_or_maintainer and not is_project_admin:
            raise ExtendedHTTPException(code=403, message=cls.ERRORS.ACCESS_DENIED)

        return project

    @classmethod
    def _lock_project_or_404(cls, session: Session, project_name: str) -> None:
        """Lock the project row before touching its registrations, so a concurrent registration waits for this
        transaction and then sees the project renamed or gone (the caller's commit releases the lock)."""
        if RepositoryRegistrationRepository.lock_project(session, project_name) is None:
            raise ExtendedHTTPException(code=404, message=cls.ERRORS.PROJECT_NOT_FOUND)

    @classmethod
    def _resolve_updated_name(cls, session: Session, project_name: str, name: str | None) -> str | None:
        if name is None:
            return None

        validated_name = cls.validate_shared_project_name(name)
        existing = application_repository.get_by_name_case_insensitive(session, validated_name)
        if existing and existing.name.lower() != project_name.lower():
            raise ExtendedHTTPException(
                code=409,
                message=cls._duplicate_project_message(existing.name),
            )

        assigned = user_project_repository.get_by_project_name(session, project_name)
        if assigned:
            raise ExtendedHTTPException(code=409, message=cls.ERRORS.NAME_ASSIGNED_USERS)

        return validated_name

    @classmethod
    def _resolve_updated_display_name(
        cls, project: Application, display_name: str | None, clear_display_name: bool
    ) -> str | None:
        if display_name is not None:
            return cls._validate_display_name(display_name) or None
        if clear_display_name:
            return None
        return project.display_name

    @classmethod
    def _resolve_updated_description(cls, description: str | None, clear_description: bool) -> tuple[str | None, bool]:
        """Return (normalized_description, clear_description) for repository forwarding."""
        if clear_description:
            return None, True
        if description is not None:
            normalized = cls._validate_project_description(description)
            # whitespace-only normalizes to None → treat as an explicit clear
            if normalized is None:
                return None, True
            return normalized, False
        return None, False

    @classmethod
    def _resolve_updated_cost_center_id(
        cls,
        session: Session,
        project: Application,
        cost_center_id: UUID | None,
        clear_cost_center: bool,
    ) -> UUID | None:
        if cost_center_id is not None:
            cost_center = cost_center_service.ensure_exists_for_project(session, cost_center_id)
            return cost_center.id
        if clear_cost_center:
            return None
        return project.cost_center_id

    @classmethod
    def _validate_chargeback_attribution(
        cls, session: Session, chargeback_attribution: str | None, resolved_cost_center_id: UUID | None
    ) -> None:
        if chargeback_attribution is None:
            return
        if chargeback_attribution not in cls.VALID_CHARGEBACK_ATTRIBUTIONS:
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.CHARGEBACK_ATTRIBUTION_INVALID)
        if chargeback_attribution != "cost_center":
            return
        if not customer_config.is_feature_enabled("costCenters"):
            raise ExtendedHTTPException(
                code=403,
                message="Feature not available",
                details="Cost centers are not enabled for this customer.",
            )
        active = (
            cost_center_repository.get_active_by_id(session, resolved_cost_center_id)
            if resolved_cost_center_id is not None
            else None
        )
        if active is None:
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.CHARGEBACK_ATTRIBUTION_NO_COST_CENTER)

    @classmethod
    def _resync_member_allocations_if_needed(
        cls,
        project_name: str,
        enforce_member_spend_limits: bool | None,
    ) -> None:
        if enforce_member_spend_limits is None:
            return
        from codemie.enterprise.litellm.project_member_runtime_sync import (  # noqa: PLC0415
            resync_project_member_allocations_sync,
        )

        try:
            resync_project_member_allocations_sync(
                project_name=project_name,
                enforce_limit=enforce_member_spend_limits,
            )
        except Exception as exc:
            logger.warning(
                f"budget_event=member_resync_on_toggle_failed component=project_service "
                f"project_name={project_name!r} enforce_limit={enforce_member_spend_limits} error={exc}"
            )

    @classmethod
    def validate_shared_project_name(cls, name: str) -> str:
        if len(name) < cls.MIN_PROJECT_NAME_LENGTH:
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.NAME_TOO_SHORT)

        if len(name) > cls.MAX_PROJECT_NAME_LENGTH:
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.NAME_TOO_LONG)

        if not cls.PROJECT_NAME_PATTERN.match(name):
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.NAME_INVALID)

        if name.lower() in cls.RESERVED_PROJECT_NAMES:
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.NAME_RESERVED_TEMPLATE.format(name=name))

        return name

    @classmethod
    def _validate_project_description(cls, description: str) -> str | None:
        stripped = description.strip()
        if not stripped:
            return None

        if len(stripped) > cls.MAX_PROJECT_DESCRIPTION_LENGTH:
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.DESC_TOO_LONG)

        return stripped

    @classmethod
    def _validate_display_name(cls, display_name: str) -> str:
        stripped = display_name.strip()
        if len(stripped) > cls.MAX_DISPLAY_NAME_LENGTH:
            raise ExtendedHTTPException(code=400, message=cls.ERRORS.DISPLAY_NAME_TOO_LONG)
        return stripped

    @staticmethod
    def _enforce_project_limit(session: Session, user: User) -> None:
        if user.is_admin:
            return

        persisted_user = user_repository.get_active_by_id(session, user.id)
        if not persisted_user:
            # Aligns with current authentication flow semantics for inactive/soft-deleted accounts.
            raise ExtendedHTTPException(code=401, message=ProjectService.ERRORS.ACCOUNT_DEACTIVATED)

        if persisted_user.project_limit is None:
            # Fail closed: non-super-admin users must never bypass limits via NULL configuration.
            raise ExtendedHTTPException(
                code=403,
                message=ProjectService.ERRORS.LIMIT_INVALID_CONFIG,
            )

        created_count = application_repository.count_shared_projects_created_by_user(session, user.id)
        if created_count < persisted_user.project_limit:
            return

        if created_count > persisted_user.project_limit:
            excess_projects = created_count - persisted_user.project_limit
            raise ExtendedHTTPException(
                code=403,
                message=ProjectService.ERRORS.LIMIT_GRANDFATHERED.format(
                    count=created_count,
                    limit=persisted_user.project_limit,
                    excess=excess_projects,
                ),
            )

        raise ExtendedHTTPException(
            code=403,
            message=ProjectService.ERRORS.LIMIT_REACHED.format(
                count=created_count,
                limit=persisted_user.project_limit,
            ),
        )

    @staticmethod
    def _duplicate_project_message(project_name: str) -> str:
        return f"Project '{project_name}' already exists. Please choose a different name."

    @classmethod
    def _check_has_no_resources(
        cls, session: Session, project_name: str, action: str, *, integrations_block: bool = False
    ) -> dict[str, int]:
        """Raise 409 if the project has any blocking resources.

        Args:
            session: Database session
            project_name: Project name to check
            action: Human-readable action word for the error message ('deleted' or 'renamed')
            integrations_block: Whether integrations block too, except the member spend limit setting.
                When False, the caller handles integrations itself.

        Returns:
            The full entity-counts dict for project_name (including integrations_count),
            so the caller can decide whether to auto-delete integrations without a second query.
        """
        entity_counts = application_repository.get_project_entity_counts_bulk(session, [project_name])
        counts = entity_counts.get(project_name, {})
        blocking_counts = {k: v for k, v in counts.items() if k != "integrations_count"}
        integrations_count = counts.get("integrations_count", 0)
        if integrations_block and integrations_count > 0:
            blocking_counts["integrations_count"] = (
                integrations_count - SettingsService.count_member_spend_limit_settings(session, project_name)
            )
        non_zero = {k: v for k, v in blocking_counts.items() if v > 0}
        if non_zero:
            raise ExtendedHTTPException(
                code=409,
                message=cls.ERRORS.HAS_RESOURCES.format(name=project_name, action=action),
                details=str(non_zero),
            )
        return counts

    @classmethod
    def delete_project(
        cls,
        session: Session,
        project_name: str,
        project_type: str,
        actor: User,
        action: str,
        creator_id: str | None = None,
    ) -> None:
        """Hard-delete a project after validating it has no assigned resources.

        Budgets and budget groups are detached first, since both hold a foreign key to the project.

        Args:
            session: Database session (caller commits/rolls back)
            project_name: Name of the project to delete
            project_type: Project type string (used for personal-project guard)
            actor: Requesting user (for logging and the activity trail)
            action: HTTP method+path string for logging (e.g., "DELETE /v1/projects/foo")
            creator_id: ID of the project creator — excluded from the assigned-users check

        Raises:
            ExtendedHTTPException 403: If project is personal
            ExtendedHTTPException 409: If project has assigned users (all users must be removed first)
            ExtendedHTTPException 409: If project has assigned resources (assistants, workflows, etc.)
        """
        if project_type == Application.ProjectType.PERSONAL:
            http_method = action.split()[0] if action else "UNKNOWN"
            logger.warning(f"personal_project_delete_blocked: user_id={actor.id}, method={http_method}")
            raise ExtendedHTTPException(code=403, message=cls.ERRORS.PERSONAL_DELETE)

        assigned = [
            up for up in user_project_repository.get_by_project_name(session, project_name) if up.user_id != creator_id
        ]
        if assigned:
            logger.warning(
                f"project_delete_blocked_by_assigned_users: project={project_name}, "
                f"user_count={len(assigned)}, by={actor.id}"
            )
            raise ExtendedHTTPException(
                code=409,
                message=cls.ERRORS.HAS_ASSIGNED_USERS.format(name=project_name),
                details=f"Assigned users: {len(assigned)}",
            )

        counts = cls._check_has_no_resources(session, project_name, "deleted")

        affected_integration_ids: list[str] = []
        if counts.get("integrations_count", 0) > 0:
            project_settings = Settings.get_by_project_names([project_name])
            for setting in project_settings:
                SettingsService.delete_setting(setting.id)
                affected_integration_ids.append(setting.id)

        affected_budget_ids = budget_repository.clear_project_on_deleted_budgets(session, project_name)
        affected_group_ids = project_budget_group_repository.clear_project_on_deleted_groups(session, project_name)

        cls._lock_project_or_404(session, project_name)
        project = application_repository.get_active_by_name(session, project_name)
        if project is None:
            raise ExtendedHTTPException(code=404, message=cls.ERRORS.PROJECT_NOT_FOUND)
        project_name_snapshot = project.name
        project_instance_id = project.project_instance_id
        RepositoryRegistrationRepository.delete_for_project(session, project_name)
        application_repository.delete_by_name(session, project_name_snapshot)
        if creator_id is not None:
            user_project_repository.remove_project(session, creator_id, project_name_snapshot)
            ProjectAssignmentService._sync_project_budget_member_removed(session, project_name_snapshot, creator_id)
            invalidate_user_from_cache(creator_id)
        activity_event_repository.insert(
            ActivityEventCreate(
                domain=ActivityDomain.PROJECT_MANAGEMENT,
                event_type=ProjectManagementEvent.PROJECT_DELETED,
                entity_type=ActivityEntityType.PROJECT,
                entity_id=project_name_snapshot,
                entity_label=project_name_snapshot,
                actor_id=actor.id,
                project_name=project_name_snapshot,
                project_instance_id=project_instance_id,
                actor_email=actor.email,
                actor_display_name=actor.name or None,
                attributes={
                    "affected_budgets": affected_budget_ids,
                    "affected_budget_groups": affected_group_ids,
                    "affected_integrations": affected_integration_ids,
                },
            ),
            session,
        )
        logger.info(f"project_deleted: project={project_name}, by={actor.id}")

    @staticmethod
    def validate_allowed_models(allowed_models: list[str] | None) -> list[str] | None:
        """Validate allowed_models field.

        Args:
            allowed_models: List of model identifiers or None (null = all models allowed)

        Returns:
            Validated allowed_models (None or list with at least 1 model)

        Raises:
            ExtendedHTTPException 400: If empty list or invalid model identifier
        """
        if allowed_models is None:
            return None

        if isinstance(allowed_models, list) and len(allowed_models) == 0:
            raise ExtendedHTTPException(
                code=400,
                message=ProjectService.ERRORS.ALLOWED_MODELS_EMPTY,
            )

        if not isinstance(allowed_models, list):
            raise ExtendedHTTPException(
                code=400,
                message="allowed_models must be a list of strings or null",
            )

        for model_id in allowed_models:
            if not isinstance(model_id, str):
                raise ExtendedHTTPException(
                    code=400,
                    message=ProjectService.ERRORS.ALLOWED_MODELS_INVALID_MODEL.format(model=model_id),
                )
            if not model_id.strip():
                raise ExtendedHTTPException(
                    code=400,
                    message=ProjectService.ERRORS.ALLOWED_MODELS_INVALID_MODEL.format(model="(empty string)"),
                )
            if not _is_valid_model_identifier(model_id):
                raise ExtendedHTTPException(
                    code=400,
                    message=ProjectService.ERRORS.ALLOWED_MODELS_INVALID_MODEL.format(model=model_id),
                )

        return allowed_models

    @staticmethod
    def ensure_chat_model_allowed(allowed_models: list[str] | None) -> None:
        """Validate that at least one web-available chat model is allowed in the given list.

        CLI-only models and routers (forbidden_for_web) may be listed, but do not count: web chat
        and the project default need a model the web can use.
        If allowed_models is None, this is valid (all models allowed by default).
        If allowed_models is a list, we need to verify it contains at least one chat model ID.

        Args:
            allowed_models: List of allowed model IDs, or None (all allowed)

        Raises:
            ExtendedHTTPException 400: If no chat models are in the allowed list
        """
        if allowed_models is None:
            return

        if not isinstance(allowed_models, list) or len(allowed_models) == 0:
            return

        from codemie.service.llm_service.llm_service import llm_service

        all_models = list(llm_service.get_all_llm_model_info())
        available_chat_model_ids = ProjectService._get_available_chat_model_ids(all_models)
        available_router_model_ids = ProjectService._get_available_router_model_ids(all_models)

        has_web_chat_model = bool(set(allowed_models) & (available_chat_model_ids | available_router_model_ids))

        if not has_web_chat_model:
            raise ExtendedHTTPException(
                code=400,
                message=ProjectService.ERRORS.ALLOWED_MODELS_NO_WEB_MODEL,
            )

    @classmethod
    def validate_default_model(cls, default_model: str | None, allowed_models: list[str] | None) -> None:
        """Validate that default_model is in allowed_models list.

        Args:
            default_model: The model ID to set as default, or None to clear it
            allowed_models: List of allowed model IDs, or None (all allowed)

        Raises:
            ExtendedHTTPException 400: If default_model not in allowed_models
        """
        if default_model is None:
            return

        if allowed_models is not None and default_model not in allowed_models:
            raise ExtendedHTTPException(
                code=400,
                message="default_model must be in allowed_models list",
            )

        # Also with no allow-list: web chat starts on the default whatever the project allows.
        if default_model in cls._get_cli_only_model_ids():
            raise ExtendedHTTPException(
                code=400,
                message=cls.ERRORS.DEFAULT_MODEL_CLI_ONLY,
            )

    @classmethod
    def ensure_default_model_available(cls, default_model: str) -> None:
        """Validate that default_model names an available chat model or router.

        Raises:
            ExtendedHTTPException 400: If default_model matches no available chat model or router
        """
        from codemie.service.llm.model_availability_service import model_aliases
        from codemie.service.llm_service.llm_service import llm_service

        all_models = list(llm_service.get_all_llm_model_info())
        available_ids = cls._get_available_chat_model_ids(all_models) | cls._get_available_router_model_ids(all_models)

        if not model_aliases(default_model) & available_ids:
            raise ExtendedHTTPException(
                code=400,
                message=cls.ERRORS.DEFAULT_MODEL_NOT_AVAILABLE.format(model=default_model),
            )

    @classmethod
    def _is_disabled_model(cls, model_name: str) -> bool:
        """True when the model is Disabled; deprecated and unknown models are not."""
        try:
            llm_service.assert_model_selectable(model_name, allow_deprecated=True)
        except ModelNotSelectableError:
            return True
        return False

    @staticmethod
    def _is_unchanged_default(model_name: str, stored_default: str | None) -> bool:
        """True when model_name is the stored default, under either of its catalog names."""
        if not stored_default:
            return False
        if model_name == stored_default:
            return True
        from codemie.service.llm.model_availability_service import model_aliases

        return bool(model_aliases(model_name) & model_aliases(stored_default))

    @classmethod
    def _assert_new_models_not_disabled(
        cls, validated_models: list[str] | None, stored_models: list[str] | None
    ) -> None:
        """Reject Disabled models newly added to the list; names already stored stay allowed."""
        if not validated_models:
            return
        from codemie.service.llm.model_availability_service import model_aliases

        stored_aliases: set[str] = set()
        for stored in stored_models or []:
            stored_aliases |= model_aliases(stored)
        for name in validated_models:
            if model_aliases(name) & stored_aliases:
                continue
            if cls._is_disabled_model(name):
                raise ExtendedHTTPException(code=400, message=cls.ERRORS.ALLOWED_MODEL_DISABLED.format(model=name))

    @classmethod
    def update_allowed_models(
        cls,
        user: User,
        project_name: str,
        allowed_models: list[str] | None,
        default_model: str | None,
    ) -> Application:
        """Validate and persist a project's allowed_models/default_model"""
        validated_models = cls.validate_allowed_models(allowed_models)
        cls.ensure_chat_model_allowed(validated_models)

        with get_session() as session:
            project = cls._find_project(session, project_name)
            cls._check_allowed_models_authorization(project, user)
            cls._assert_new_models_not_disabled(validated_models, project.allowed_models)

            effective_default_model = default_model if default_model is not None else project.default_model
            cls.validate_default_model(effective_default_model, validated_models)
            if validated_models is None and default_model is not None:
                cls.ensure_default_model_available(default_model)

            if effective_default_model:
                try:
                    llm_service.assert_model_selectable(
                        effective_default_model,
                        allow_deprecated=cls._is_unchanged_default(effective_default_model, project.default_model),
                    )
                except ModelNotSelectableError as exc:
                    if cls._is_disabled_model(effective_default_model):
                        raise ExtendedHTTPException(
                            code=400,
                            message=cls.ERRORS.DEFAULT_MODEL_DISABLED.format(model=effective_default_model),
                        ) from exc
                    raise ExtendedHTTPException(code=400, message="Model not selectable", details=str(exc)) from exc

            if validated_models is not None and effective_default_model is None:
                raise ExtendedHTTPException(
                    code=400,
                    message=cls.ERRORS.DEFAULT_MODEL_REQUIRED_WITH_ALLOWED_MODELS,
                )

            return cls._persist_allowed_models(
                session, project_name, validated_models, effective_default_model, actor=user
            )

    @classmethod
    def reset_allowed_models(cls, user: User, project_name: str) -> Application:
        """Reset a project's allowed_models and default_model to the platform defaults (no restriction)"""
        with get_session() as session:
            project = cls._find_project(session, project_name)
            cls._check_allowed_models_authorization(project, user)

            return cls._persist_allowed_models(session, project_name, None, None, actor=user)

    @staticmethod
    def _get_available_chat_model_ids(all_models: list) -> set[str]:
        """Deployment_names of plain (non-router) chat models available on the web."""
        return {
            model.deployment_name
            for model in all_models
            if not model.is_declared_litellm_router() and model.forbidden_for_web is not True
        }

    @staticmethod
    def _get_cli_only_model_ids() -> set[str]:
        """Identifiers (deployment and base names) of CLI-only models and routers: forbidden_for_web."""
        from codemie.service.llm_service.llm_service import llm_service

        cli_only: set[str] = set()
        for model in llm_service.get_all_llm_model_info():
            if model.forbidden_for_web is True:
                cli_only.update({model.deployment_name, model.base_name})
        for router in llm_service.get_llm_routers():
            if router.forbidden_for_web is True:
                cli_only.add(router.base_name)
        return cli_only

    @staticmethod
    def _get_available_router_model_ids(all_models: list) -> set[str]:
        """Base_names of enabled, non-forbidden_for_web switchyard and litellm_auto routers."""
        from codemie.service.llm_service.llm_service import llm_service

        switchyard_router_ids = {
            router.base_name
            for router in llm_service.get_llm_routers()
            if router.enabled and not router.forbidden_for_web
        }

        litellm_auto_router_ids = {
            model.base_name
            for model in all_models
            if model.is_declared_litellm_router() and model.enabled and not model.forbidden_for_web
        }

        return switchyard_router_ids | litellm_auto_router_ids

    @classmethod
    def _find_project(cls, session: Session, project_name: str) -> Application:
        """Look up and lock a project row by name (case-insensitive)"""
        project = session.execute(
            select(Application).where(func.lower(Application.name) == project_name.lower()).with_for_update()
        ).scalar_one_or_none()

        if not project:
            raise ExtendedHTTPException(code=404, message=cls.ERRORS.PROJECT_NOT_FOUND)

        return project

    @classmethod
    def _check_allowed_models_authorization(cls, project: Application, user: User) -> None:
        """Check if user is authorized to update allowed_models (admin or maintainer)."""
        if not project.is_managed_by(user):
            raise ExtendedHTTPException(
                code=403,
                message=cls.ERRORS.ALLOWED_MODELS_UNAUTHORIZED,
            )

    @classmethod
    def _persist_allowed_models(
        cls,
        session: Session,
        project_name: str,
        allowed_models: list[str] | None,
        default_model: str | None,
        actor: User,
    ) -> Application:
        """Lock the project row and persist allowed_models/default_model.

        Shared by `update_allowed_models` and `reset_allowed_models` for the
        lookup-lock-mutate-commit sequence; callers are responsible for validation.

        Raises:
            ExtendedHTTPException 404: project not found
            ExtendedHTTPException 500: persistence failure
        """
        project = cls._find_project(session, project_name)
        change_attributes = build_change_attributes(
            {"allowed_models": project.allowed_models, "default_model": project.default_model},
            {"allowed_models": allowed_models, "default_model": default_model},
            value_fields=("allowed_models", "default_model"),
        )

        project.allowed_models = allowed_models
        project.default_model = default_model
        session.add(project)
        if change_attributes["updated_fields"]:
            activity_event_repository.insert(
                ActivityEventCreate(
                    domain=ActivityDomain.PROJECT_MANAGEMENT,
                    event_type=ProjectManagementEvent.PROJECT_UPDATED,
                    entity_type=ActivityEntityType.PROJECT,
                    entity_id=project.name,
                    entity_label=project.display_name or project.name,
                    actor_id=actor.id,
                    project_name=project.name,
                    actor_email=actor.email,
                    actor_display_name=actor.name or None,
                    attributes=change_attributes,
                ),
                session,
            )

        try:
            session.commit()
            session.refresh(project)
            session.expunge(project)
        except Exception:
            logger.exception("Failed to persist allowed_models for project %s", project_name)
            session.rollback()
            raise ExtendedHTTPException(code=500, message="Failed to update project allowed models")

        logger.info(
            f"project_updated: project={project.name!r}, by={actor.id}, "
            f"updated_fields={change_attributes['updated_fields']}, domain=project_management"
        )
        return project


project_service = ProjectService()
