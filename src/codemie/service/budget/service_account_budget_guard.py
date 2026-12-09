# Copyright 2026 EPAM Systems, Inc. ("EPAM")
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

"""Rejects a personal-budget charge for a service account that belongs to a project with an active budget.

Personal-budget spend cannot be charged back to a project, so the web and CLI runtimes call this guard
exactly where they would otherwise fall through to the personal budget.
"""

from __future__ import annotations

from collections.abc import Callable

from cachetools import TTLCache

from codemie.configs import config, logger
from codemie.core.exceptions import ServiceAccountBudgetCheckUnavailable, ServiceAccountPersonalChargeRejected
from codemie.repository.project_budget_repository import project_budget_assignment_repository
from codemie.rest_api.security.user_type_validator import SERVICE_ACCOUNT_USER_TYPE
from codemie.service.budget.budget_enums import BudgetCategory

CategoryResolver = Callable[[set[BudgetCategory]], BudgetCategory]

_CATEGORY_LABELS: dict[BudgetCategory, str] = {
    BudgetCategory.PLATFORM: "platform-models",
    BudgetCategory.PREMIUM_MODELS: "premium-models",
    BudgetCategory.CLI: "CLI",
}
_PERSONAL_BUDGET_MESSAGE = "Request blocked: this service account can't use its personal budget."
_SET_DEFAULT_PROJECT_HINT = "Set a default project with a budget."
_LOOKUP_FAILED_MESSAGE = "Request blocked: project budgets could not be verified. Try again later."

_personal_charge_blocked_cache: TTLCache[str, bool] = TTLCache(
    maxsize=config.BUDGET_RESOLUTION_CACHE_MAX_SIZE,
    ttl=config.BUDGET_RESOLUTION_CACHE_TTL,
)


def clear_service_account_guard_cache() -> None:
    _personal_charge_blocked_cache.clear()


def guard_personal_charge_sync(  # noqa: PLR0913 - keyword-only; each value feeds the message or the log line
    *,
    user_id: str | None,
    project: str | None,
    project_named: bool,
    personal_project: str | None,
    resolve_category: CategoryResolver,
    component: str,
) -> None:
    if not _guard_applies(user_id):
        return
    blocked = _personal_charge_blocked_cache.get(user_id)
    if blocked is None:
        try:
            blocked = _load_personal_charge_blocked_sync(user_id)
        except Exception as exc:
            raise _lookup_failed(user_id, component, exc) from exc
        _personal_charge_blocked_cache[user_id] = blocked
    if not blocked:
        return

    categories: set[BudgetCategory] | None = None
    if project:
        try:
            categories = _load_project_categories_sync(project)
        except Exception as exc:
            _log_label_failure(user_id, project, component, exc)
    raise _rejection(
        user_id=user_id,
        project=project,
        project_named=project_named,
        personal_project=personal_project,
        categories=categories,
        resolve_category=resolve_category,
        component=component,
    )


async def guard_personal_charge(  # noqa: PLR0913 - keyword-only; each value feeds the message or the log line
    *,
    user_id: str | None,
    project: str | None,
    project_named: bool,
    personal_project: str | None,
    resolve_category: CategoryResolver,
    component: str,
) -> None:
    if not _guard_applies(user_id):
        return
    blocked = _personal_charge_blocked_cache.get(user_id)
    if blocked is None:
        try:
            blocked = await _load_personal_charge_blocked(user_id)
        except Exception as exc:
            raise _lookup_failed(user_id, component, exc) from exc
        _personal_charge_blocked_cache[user_id] = blocked
    if not blocked:
        return

    categories: set[BudgetCategory] | None = None
    if project:
        try:
            categories = await _load_project_categories(project)
        except Exception as exc:
            _log_label_failure(user_id, project, component, exc)
    raise _rejection(
        user_id=user_id,
        project=project,
        project_named=project_named,
        personal_project=personal_project,
        categories=categories,
        resolve_category=resolve_category,
        component=component,
    )


def _guard_applies(user_id: str | None) -> bool:
    from codemie.service.budget.feature_gate import is_budget_enforcement_active

    return bool(user_id) and is_budget_enforcement_active()


def _load_personal_charge_blocked_sync(user_id: str) -> bool:
    from sqlmodel import Session

    from codemie.clients.postgres import PostgresClient

    with Session(PostgresClient.get_engine()) as session:
        return project_budget_assignment_repository.is_member_of_budgeted_project_sync(
            session, user_id, SERVICE_ACCOUNT_USER_TYPE
        )


async def _load_personal_charge_blocked(user_id: str) -> bool:
    from codemie.clients.postgres import get_async_session

    async with get_async_session() as session:
        return await project_budget_assignment_repository.is_member_of_budgeted_project(
            session, user_id, SERVICE_ACCOUNT_USER_TYPE
        )


def _load_project_categories_sync(project: str) -> set[BudgetCategory]:
    from sqlmodel import Session

    from codemie.clients.postgres import PostgresClient

    with Session(PostgresClient.get_engine()) as session:
        values = project_budget_assignment_repository.get_active_budget_categories_sync(session, project)
    return {BudgetCategory(value) for value in values}


async def _load_project_categories(project: str) -> set[BudgetCategory]:
    from codemie.clients.postgres import get_async_session

    async with get_async_session() as session:
        values = await project_budget_assignment_repository.get_active_budget_categories(session, project)
    return {BudgetCategory(value) for value in values}


def _lookup_failed(user_id: str, component: str, exc: Exception) -> ServiceAccountBudgetCheckUnavailable:
    logger.warning(
        f"budget_event=service_account_guard_lookup_failed component={component} user_id={user_id!r} error={exc}"
    )
    return ServiceAccountBudgetCheckUnavailable(_LOOKUP_FAILED_MESSAGE)


def _log_label_failure(user_id: str, project: str, component: str, exc: Exception) -> None:
    logger.warning(
        f"budget_event=service_account_rejection_label_failed component={component} "
        f"user_id={user_id!r} project_name={project!r} error={exc}"
    )


def _rejection(  # noqa: PLR0913 - keyword-only; each value feeds the message or the log line
    *,
    user_id: str,
    project: str | None,
    project_named: bool,
    personal_project: str | None,
    categories: set[BudgetCategory] | None,
    resolve_category: CategoryResolver,
    component: str,
) -> ServiceAccountPersonalChargeRejected:
    category: BudgetCategory | None = None
    if project and categories is not None:
        try:
            category = resolve_category(categories)
        except Exception as exc:
            _log_label_failure(user_id, project, component, exc)

    details: str | None = None
    if category is not None:
        label = _CATEGORY_LABELS.get(category, category.value)
        target = f"project '{project}'" if project_named else f"default project '{project}'"
        if category in categories:
            reason, message = "no_allocation", f"Request blocked: no allocation in the {label} budget of {target}."
        else:
            reason, message = "no_budget", f"Request blocked: {target} has no {label} budget."
    elif personal_project:
        reason, message = "personal_default", _PERSONAL_BUDGET_MESSAGE
        details = f"Its default project '{personal_project}' is personal. {_SET_DEFAULT_PROJECT_HINT}"
    elif project:
        reason, message = "label_unavailable", _PERSONAL_BUDGET_MESSAGE
    else:
        reason, message, details = "no_project", _PERSONAL_BUDGET_MESSAGE, _SET_DEFAULT_PROJECT_HINT

    category_value = category.value if category else None
    logger.info(
        f"budget_event=service_account_personal_charge_rejected component={component} user_id={user_id!r} "
        f"project_name={project or personal_project!r} project_named={project_named} "
        f"budget_category={category_value!r} reason={reason}"
    )
    return ServiceAccountPersonalChargeRejected(message, details)
