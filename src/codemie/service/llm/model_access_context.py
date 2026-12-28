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

"""Who a model call acts for, and what is read for them once per request or job.

A model-access scope holds the user (loaded at most once when only the id is known), the cohort entry (read at
most once, on first use) and the user's model overrides. It is a context variable, so asyncio.to_thread shares it;
a plain thread shares it only after restore_logging_context re-enters a snapshot taken with copy_logging_context.
Nothing survives the scope, so a deleted cohort applies from the next request.

`None`, `''` and `'-'` all mean no identity: the cohort step is skipped, logged with its call site and counted.
A failed cohort read refuses the call with CohortAccessUnavailableException (503, retryable): it is logged and
counted, and never remembered, so the next call reads again.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from codemie.configs import logger
from codemie.configs.customer_config import customer_config
from codemie.core.exceptions import CohortAccessUnavailableException
from codemie.service.cohort.cohort_access_reader import CohortLimit, cohort_list_for_user
from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService
from codemie.service.monitoring.metrics_constants import COHORT_STEP_SKIPPED_TOTAL_METRIC

if TYPE_CHECKING:
    from codemie.rest_api.models.user_model_override import UserModelOverride
    from codemie.rest_api.security.user import User

COHORT_FEATURE = "cohortsEnabled"
_NO_IDENTITY = (None, "", "-")
_UNREAD: Any = object()


def _normalise(user_id: str | None) -> str | None:
    return None if user_id in _NO_IDENTITY else str(user_id)


def _identity(user: User | str | None) -> tuple[str | None, User | None]:
    """The normalised id and, when one was given, the user object."""
    if user is None or isinstance(user, str):
        return _normalise(user), None
    user_id = _normalise(getattr(user, "id", None))
    return user_id, user if user_id is not None else None


@dataclass
class ModelAccessScope:
    """One request's or job's model-access state."""

    user_id: str | None = None
    user: User | None = field(default=None, repr=False)
    user_missing: bool = False
    cohort: Any = _UNREAD
    overrides: dict[tuple[str, str], UserModelOverride | None] = field(default_factory=dict)


_scope: ContextVar[ModelAccessScope | None] = ContextVar("model_access_scope", default=None)


@contextmanager
def model_access_scope(user: User | str | None) -> Iterator[None]:
    """Open a fresh scope acting for the user, or for the user id, for the duration of the block."""
    user_id, known_user = _identity(user)
    token = _scope.set(ModelAccessScope(user_id=user_id, user=known_user))
    try:
        yield
    finally:
        _scope.reset(token)


def current_scope() -> ModelAccessScope | None:
    """The open scope, or None outside any scope."""
    return _scope.get()


def enter_scope(scope: ModelAccessScope | None) -> None:
    """Re-enter a scope captured elsewhere (a logging snapshot restored in a worker thread)."""
    _scope.set(scope)


def set_scope_user(user: User | str | None) -> None:
    """Set who the open scope acts for, once authentication knows; a different user is read afresh."""
    scope = _scope.get()
    if scope is None:
        return
    user_id, known_user = _identity(user)
    if user_id != scope.user_id:
        scope.user_id = user_id
        scope.cohort = _UNREAD
    elif known_user is None:
        return
    scope.user = known_user
    scope.user_missing = False


def current_user_id() -> str | None:
    """The user the open scope acts for, or None when there is no scope or no identity."""
    scope = _scope.get()
    return scope.user_id if scope is not None else None


def _load_user(user_id: str) -> User | None:
    from codemie.clients.postgres import get_session
    from codemie.service.user.user_by_id_loader import load_user_by_id

    with get_session() as session:
        return load_user_by_id(session, user_id).user


def _scope_user(scope: ModelAccessScope) -> User | None:
    """The scope's user, loaded by id at most once; a failed load is not remembered."""
    if scope.user is None and scope.user_id is not None and not scope.user_missing:
        scope.user = _load_user(scope.user_id)
        scope.user_missing = scope.user is None
    return scope.user


def has_project_access(user_id: str | None, project_name: str) -> bool:
    """Whether the user (None: the scope's user) has access to the project; False when no active user is found."""
    scope = _scope.get()
    wanted = _normalise(user_id)
    if scope is not None and wanted in (None, scope.user_id):
        user = _scope_user(scope)
    else:
        user = _load_user(wanted) if wanted is not None else None
    return user is not None and user.has_access_to_application(project_name)


def _report_skip(call_site: str, reason: str) -> None:
    BaseMonitoringService.send_count_metric(
        name=COHORT_STEP_SKIPPED_TOTAL_METRIC,
        attributes={"reason": reason, "call_site": call_site},
    )


def cohort_feature_enabled() -> bool:
    """Whether the cohort step is switched on at all; a cheap check that reads nothing for the user."""
    return customer_config.is_feature_enabled(COHORT_FEATURE)


def cohort_limit(call_site: str) -> CohortLimit | None:
    """The current user's cohort limit (allowed models and the cohorts' defaults), or None when the cohort step
    does not apply.

    Raises CohortAccessUnavailableException when the cohort lists cannot be read.
    """
    if not cohort_feature_enabled():
        return None
    scope = _scope.get()
    user_id = scope.user_id if scope is not None else None
    if user_id is None:
        logger.warning(f"cohort_step_event=skipped reason=no_identity call_site={call_site!r}")
        _report_skip(call_site, "no_identity")
        return None
    if scope.cohort is not _UNREAD:
        return scope.cohort
    try:
        cohort = cohort_list_for_user(user_id)
    except Exception as e:
        logger.error(
            f"cohort_step_event=refused reason=read_failed call_site={call_site!r} user_id={user_id!r} "
            f"error={type(e).__name__}: {e}",
            exc_info=True,
        )
        _report_skip(call_site, "read_failed")
        raise CohortAccessUnavailableException from e
    scope.cohort = cohort
    return cohort


def cohort_list(call_site: str) -> frozenset[str] | None:
    """The models the current user's cohorts limit them to, or None when the cohort step does not apply."""
    limit = cohort_limit(call_site)
    return limit.models if limit is not None else None


def cohort_defaults(call_site: str) -> tuple[str, ...]:
    """The defaults of the current user's limiting cohorts in cohort order; empty without a cohort limit."""
    limit = cohort_limit(call_site)
    return limit.defaults if limit is not None else ()
