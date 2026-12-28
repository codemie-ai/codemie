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

"""Which models a user may use in a project, decided in one place.

For a user limited by a cohort (or whose cohort could not be read) two steps apply:

1. Platform: the model is live: known, not disabled, and so is every model it calls as a router (Switchyard or
   LiteLLM auto-router), its classifier included.
2. The first source that exists decides alone (DecidingSource): the user's personal override in the project when it
   has a live model, then the project's model list, then the cohort. Override and list count only with their feature
   flag on and in a project the user has access to. Under them a router needs only its own name; under the cohort
   it needs its own name and every model it calls.

The cohort is needed only when it decides: a failed read is remembered and raised (503) at that point. A project
access, override or list that cannot be read is a 503 too.

When no cohort limit applies (flag off, no identity, no limited cohort) every answer is the one the project policy
and the override give today, the platform step included: the platform-disabled check stays where it is today (model
lookup and resolve_disabled_model), so it is not added here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from enum import StrEnum
from functools import cached_property
from typing import TYPE_CHECKING, NamedTuple

from codemie.configs import logger
from codemie.configs.customer_config import customer_config
from codemie.core.exceptions import (
    CohortAccessUnavailableException,
    ModelAvailabilityException,
    ModelNotWhitelistedException,
    NoAllowedModelException,
    NotFoundException,
    capped_names,
)
from codemie.service.catalog_helpers import catalog_base_name, catalog_entry, model_aliases, model_in_override
from codemie.service.llm.model_access_context import cohort_defaults, cohort_list, has_project_access
from codemie.service.llm.model_availability_service import (
    PROJECT_MODEL_OVERRIDE_FEATURE,
    USER_MODEL_OVERRIDE_FEATURE,
    ModelAvailabilityService,
    PolicyMode,
    ProjectModelPolicy,
)
from codemie.service.llm.user_override_cache import load_user_override
from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService
from codemie.service.monitoring.metrics_constants import MODEL_AVAILABILITY_FALLBACKS_TOTAL_METRIC, MetricsAttributes

if TYPE_CHECKING:
    from codemie.configs.llm_config import LLMModel, LLMRouter
    from codemie.core.models import Application
    from codemie.rest_api.models.user_model_override import UserModelOverride
    from codemie.service.llm_service.llm_service import LLMService


_UNREAD = object()
_PLATFORM = "platform"


class DecidingSource(StrEnum):
    """Whose list decides which models a cohort-limited user may use."""

    OVERRIDE = "override"
    PROJECT = "project"
    COHORT = "cohort"


class RouterModels(NamedTuple):
    """The models a router can call; tiers is None when an auto-router does not declare them."""

    tiers: tuple[str, ...] | None
    classifier: str | None

    def called(self) -> list[str]:
        """Every model the router can call, once each, the classifier after the tiers."""
        return list(dict.fromkeys(n for n in (*(self.tiers or ()), self.classifier) if n))


def router_models(router: LLMRouter | None, entry: LLMModel | None) -> RouterModels | None:
    """The models a Switchyard router, or else a catalog entry declared as a LiteLLM auto-router, can call;
    None when neither is a router."""
    if router is not None:
        config = router.switchyard
        return RouterModels((config.capable_model, config.efficient_model), config.classifier_model)
    if entry is None or not entry.is_declared_litellm_router():
        return None
    tiers = entry.litellm_router.tiers
    return RouterModels(
        tiers and tuple(tier.model for tier in (tiers.simple, tiers.medium, tiers.complex, tiers.reasoning)),
        entry.litellm_router.classifier_model,
    )


def _llm_service() -> LLMService:
    # Imported at call time: llm_service imports this package's modules.
    from codemie.service.llm_service.llm_service import llm_service

    return llm_service


_COHORT_CAUSE = "is not allowed by your cohort"


def _read_or_refuse[T](what: str, read: Callable[[], T]) -> T:
    """The value read, or a retryable refusal naming what could not be read."""
    try:
        return read()
    except NotFoundException:
        raise
    except Exception as e:
        logger.error(
            f"model_access_event=refused reason=read_failed what={what!r} error={type(e).__name__}: {e}", exc_info=True
        )
        raise CohortAccessUnavailableException(what) from e


def _and_join(names: list[str]) -> str:
    """'a', 'a and b', 'a, b and c'."""
    return " and ".join(filter(None, (", ".join(names[:-1]), names[-1]))) if names else ""


class ModelAccess:
    """The models one user may use in one project. Build it per request or job with for_user."""

    def __init__(self, user_id: str | None, project: Application | str | None):
        self.user_id = user_id
        self.project = project
        if isinstance(project, str) or project is None:
            self.project_name = project
        else:
            self.project_name = getattr(project, "name", None) or getattr(project, "id", None)
        self._cohort = _UNREAD

    @classmethod
    def for_user(cls, user_id: str | None, project: Application | str | None) -> ModelAccess:
        """The access of user_id (None when unknown) in project (None for no project step)."""
        return cls(user_id, project)

    # ---- what is read ----------------------------------------------------------------------------------

    def _cohort_list(self, call_site: str) -> frozenset[str] | None:
        """Read once per instance, a failure included: it is raised again whenever the cohort is needed."""
        if self._cohort is _UNREAD:
            try:
                self._cohort = cohort_list(call_site)
            except CohortAccessUnavailableException as e:
                self._cohort = e
        if isinstance(self._cohort, CohortAccessUnavailableException):
            raise self._cohort
        return self._cohort

    def is_unlimited(self, call_site: str) -> bool:
        """Whether no cohort limit applies; False when the cohort could not be read."""
        try:
            return self._cohort_list(call_site) is None
        except CohortAccessUnavailableException:
            return False

    def ensure_cohort_known(self, call_site: str) -> None:
        """Raise CohortAccessUnavailableException when the cohort could not be read."""
        self._cohort_list(call_site)

    @cached_property
    def source(self) -> DecidingSource:
        """Whose list decides; only for a limited user."""
        if not self._lists_apply:
            return DecidingSource.COHORT
        if self._limited_override is not None:
            return DecidingSource.OVERRIDE
        if self._limited_policy.mode != PolicyMode.UNRESTRICTED:
            return DecidingSource.PROJECT
        return DecidingSource.COHORT

    @cached_property
    def _lists_apply(self) -> bool:
        """Whether the project counts: a model list feature is on and the user has access to the project."""
        features = (PROJECT_MODEL_OVERRIDE_FEATURE, USER_MODEL_OVERRIDE_FEATURE)
        if not self.project_name or not any(customer_config.is_feature_enabled(f) for f in features):
            return False
        return _read_or_refuse("project access", lambda: has_project_access(self.user_id, self.project_name))

    @cached_property
    def _limited_override(self) -> UserModelOverride | None:
        """The override as a deciding source: None when it has no live model."""
        override = _read_or_refuse("personal model list", lambda: self._override)
        if override is None or not any(self._platform_allows(m) for m in override.allowed_models or ()):
            return None
        return override

    @cached_property
    def _limited_policy(self) -> ProjectModelPolicy:
        return _read_or_refuse("project model list", lambda: self._membership_policy)

    @cached_property
    def _override(self) -> UserModelOverride | None:
        if not self.user_id or not self.project_name:
            return None
        if not customer_config.is_feature_enabled(USER_MODEL_OVERRIDE_FEATURE):
            return None
        return load_user_override(self.user_id, self.project_name)

    @cached_property
    def _membership_policy(self) -> ProjectModelPolicy:
        """For membership only, so a whitelist without a default does not fail a check or a listing."""
        return ProjectModelPolicy.for_project(self.project, require_default=False)

    def _policy(self) -> ProjectModelPolicy:
        """For choose, built as today's callers build it (a missing default raises)."""
        return ProjectModelPolicy.for_project(self.project)

    @cached_property
    def _catalog(self) -> list[LLMModel]:
        return _llm_service().get_all_llm_model_info()

    @cached_property
    def _routers(self) -> dict[str, LLMRouter]:
        return {r.base_name: r for r in _llm_service().get_llm_routers(self._catalog) if r.enabled}

    # ---- the steps -------------------------------------------------------------------------------------

    def _is_enabled(self, name: str) -> bool:
        """In the catalog or an enabled router, and not disabled. A name removed from the catalog fails here, so it
        goes through the fallback chain instead of a provider's unchecked default."""
        known = catalog_entry(name, self._catalog) is not None or name in self._routers
        return known and not _llm_service().is_disabled_for_execution(name, self._catalog)

    def _dead_router_models(self, name: str) -> list[str]:
        """The models a router calls that are disabled or no longer available; empty for any other name."""
        models = self._router_models(name)
        return [n for n in models.called() if not self._is_enabled(n)] if models is not None else []

    def _platform_allows(self, name: str) -> bool:
        return self._is_enabled(name) and not self._dead_router_models(name)

    @staticmethod
    def _in_cohort(cohort: frozenset[str], name: str) -> bool:
        return not model_aliases(name).isdisjoint(cohort)

    def _cohort_allows(self, cohort: frozenset[str], name: str) -> bool:
        """The name is in the cohort and, for a router, so is every model it calls; undeclared tiers are refused."""
        models = self._router_models(name)
        if models is None:
            return self._in_cohort(cohort, name)
        return (
            self._in_cohort(cohort, name)
            and models.tiers is not None
            and not self._models_outside_cohort(cohort, models)
        )

    def _router_models(self, name: str) -> RouterModels | None:
        """The models a Switchyard or LiteLLM auto-router can call; None for a name that is not a router."""
        router = self._routers.get(name)
        return router_models(router, None if router is not None else catalog_entry(name, self._catalog))

    def _models_outside_cohort(self, cohort: frozenset[str], models: RouterModels) -> list[str]:
        return [n for n in models.called() if not self._in_cohort(cohort, n)]

    def _project_allows(self, *names: str) -> bool:
        """Without a cohort limit: the personal override when one exists, else the project policy."""
        if self._override is not None:
            return any(model_in_override(self._override.allowed_models, *model_aliases(n)) for n in names)
        return self._membership_policy.allows(*names)

    def _allows(self, *names: str | None, call_site: str = "model_access") -> bool:
        names = tuple(n for n in names if n)
        if not names:
            return False
        if self.is_unlimited(call_site):
            return self._project_allows(*names)
        if self.source is DecidingSource.COHORT:
            self.ensure_cohort_known(call_site)
        return self._platform_allows(names[0]) and self._source_allows(*names)

    def _source_allows(self, *names: str) -> bool:
        """Whether the deciding source's list has the model."""
        if self.source is DecidingSource.OVERRIDE:
            return any(model_in_override(self._limited_override.allowed_models, *model_aliases(n)) for n in names)
        if self.source is DecidingSource.PROJECT:
            return self._limited_policy.allows(*names)
        cohort = self._cohort_list("model_access")
        return any(self._cohort_allows(cohort, n) for n in names)

    # ---- public API ------------------------------------------------------------------------------------

    def allows(self, model: str | None) -> bool:
        """Whether the user may use the model."""
        return self._allows(model)

    def filter(self, models: list[LLMModel]) -> list[LLMModel]:
        """The models the user may use, matched by base_name or deployment_name."""
        return [m for m in models if self._allows(m.base_name, m.deployment_name, call_site="model_access_filter")]

    def is_router(self, name: str | None) -> bool:
        """Whether the name is an enabled Switchyard router (a virtual model) rather than a deployment."""
        return bool(name) and name in self._routers

    def runs_in_router(self, router: str | None, model: str) -> bool:
        """Whether the user may use the router and it calls the model, as a tier or its classifier."""
        models = self._router_models(router) if router else None
        if models is None or not self._allows(router):
            return False
        names = model_aliases(model)
        return any(not names.isdisjoint(model_aliases(called)) for called in models.called())

    def default_order(self) -> list[str]:
        """For a limited user, the base names a replacement is looked for in, best first; not checked here."""
        return list(dict.fromkeys(name for name in map(catalog_base_name, self._fallback_chain()) if name))

    def supports_tools(self, name: str) -> bool:
        """Whether a model can call tools: a router when both of its models can; a name the catalog does not
        know is not judged here, so it is taken as capable."""
        router = self._routers.get(name)
        if router is not None:
            tiers = (router.switchyard.capable_model, router.switchyard.efficient_model)
            return all(self.supports_tools(m) for m in tiers)
        entry = catalog_entry(name, self._catalog)
        if entry is None or entry.features is None:
            return True
        return entry.features.tools is not False

    def choose(
        self,
        candidates: list[str | None],
        *,
        context: str,
        require: Callable[[str], bool] | None = None,
        unmet: str = "",
    ) -> str:
        """The first allowed candidate, else the first allowed model in default_order.

        A candidate keeps the name it was given; a fallback is returned as a base name. A substitution is
        logged and counted. Raises NoAllowedModelException when no model is allowed at all, and
        ModelNotWhitelistedException naming the allowed models when require rejects every one of them; unmet
        words that condition, as in "cannot call tools".
        """
        present = [c for c in candidates if c]
        requested = present[0] if present else ""
        if self.is_unlimited(context):
            # Today's resolution reports its own substitution.
            resolved = self._choose_unlimited(present, context)
            if require is None or (resolved and require(resolved)):
                return resolved
            requested = resolved
            chosen = next((n for n in self._catalog_order() if self._allows(n) and require(n)), None)
        else:
            chosen = self._choose_limited(present, require)
        if chosen is None:
            raise self._refusal(requested, require, unmet)
        if requested and chosen != requested:
            self._report_fallback(requested, chosen, context, unmet)
        return chosen

    def choose_for_new_work(self, requested: str | None, *, context: str, selectable: Callable[[str], bool]) -> str:
        """choose, where a replacement must also be selectable for new work; the requested model is kept as is.

        Under a cohort limit, raises NoAllowedModelException naming the allowed but unselectable models when no
        replacement is left."""
        try:
            return self.choose([requested], context=context, require=lambda n: n == requested or selectable(n))
        except ModelNotWhitelistedException:
            if self.is_unlimited(context):
                raise
            unselectable = [name for name in self._catalog_order() if self._allows(name)]
            reason = self._router_refusal_reason(requested)
            raise self._nothing_allowed(unselectable, reason=reason, require=selectable) from None

    def check(self, model: str) -> None:
        """Refuse a model the user may not use. Never substitutes."""
        if not self._allows(model):
            raise self._refusal(model)
        logger.info(f"model_availability_event=validation_allowed project={self.project_name!r} model={model!r}")

    def ensure_project_exists(self) -> None:
        """For a limited user, raise NotFoundException when a project that counts does not exist."""
        if self._lists_apply and self.source is DecidingSource.COHORT:
            _read_or_refuse(
                "project model list",
                lambda: ProjectModelPolicy.for_project(self.project, strict=True, require_default=False),
            )

    def substitution_reason(self, configured: str, chosen: str) -> str:
        """For display: why the configured model was replaced."""
        step = self._refusing_step(configured)
        if step == _PLATFORM:
            return "The configured model is disabled. An available fallback is used."
        if step == DecidingSource.OVERRIDE:
            return (
                "The configured model is not in your personal model list for this project. "
                "An available fallback is used."
            )
        if step != DecidingSource.COHORT:
            return "The configured model is not available in this project. An available project fallback is used."
        defaults = frozenset(cohort_defaults("model_access_substitution"))
        source = "Your cohort's default model" if self._in_cohort(defaults, chosen) else "An available fallback"
        return f"The configured model {_COHORT_CAUSE}. {source} is used."

    # ---- today's behaviour, used when no cohort list applies --------------------------------------------

    def _choose_unlimited(self, present: list[str], context: str) -> str:
        """Today's resolution: the override's chain when one exists, else the project policy."""
        resolved = ModelAvailabilityService.resolve_user_override_model(
            present[0] if present else None, self.user_id, self.project_name
        )
        return resolved or self._policy().choose(present, context=context) or ""

    # ---- the limited user's chain -----------------------------------------------------------------------

    def _choose_limited(self, present: list[str], require: Callable[[str], bool] | None) -> str | None:
        def usable(name: str | None) -> bool:
            return bool(name) and self._allows(name) and (require is None or require(name))

        chosen = next((c for c in present if usable(c)), None)
        if chosen is not None:
            return chosen
        return next((name for name in map(catalog_base_name, self._fallback_chain()) if usable(name)), None)

    def _fallback_chain(self) -> Iterable[str | None]:
        if self.source is DecidingSource.OVERRIDE:
            yield self._limited_override.default_model
        if self._lists_apply:
            yield self._limited_policy.default_model
        yield self._platform_default()
        if self.source is DecidingSource.COHORT:
            yield from cohort_defaults("model_access")
        yield from self._catalog_order()

    @staticmethod
    def _platform_default() -> str | None:
        try:
            return _llm_service().default_llm_model
        except ValueError:
            return None

    def _catalog_order(self) -> list[str]:
        return [m.base_name for m in self._catalog if m.enabled] + list(self._routers)

    # ---- refusals and reporting -------------------------------------------------------------------------

    def _router_refusal(self, name: str | None) -> tuple[bool, str] | None:
        """Why the cohort rejects a router: whether its own name is missing from the cohort, and its models the
        cohort does not allow; None when the name is not a router or it is not the cohort that refuses it."""
        models = self._router_models(name) if name else None
        if models is None or self._refusing_step(name) != DecidingSource.COHORT:
            return None
        cohort = self._cohort_list("model_access_refusal")
        not_selected = not self._in_cohort(cohort, name)
        blocked = [
            f"{m} (classifier)" if m == models.classifier else m for m in self._models_outside_cohort(cohort, models)
        ]
        if not (not_selected or blocked):
            return None
        return not_selected, _and_join(blocked)

    def _router_refusal_reason(self, name: str | None) -> str:
        """The router refusal as a sentence naming the router; empty when the cohort does not refuse it."""
        refusal = self._router_refusal(name)
        if refusal is None:
            return ""
        not_selected, blocked = refusal
        uses = f"uses {blocked}, which your cohort does not allow" if blocked else ""
        if not not_selected:
            return f"Router '{name}' {uses}"
        return f"Router '{name}' is not selected in your cohort" + (f", and it {uses}" if uses else "")

    def _router_refusal_clause(self, name: str) -> str:
        """The router refusal as a clause following "is not allowed by your cohort:"."""
        refusal = self._router_refusal(name)
        if refusal is None:
            return ""
        not_selected, blocked = refusal
        uses = f"it uses {blocked}, which your cohort does not allow" if blocked else ""
        if not not_selected:
            return uses
        return "the router itself is not selected" + (f", and {uses}" if uses else "")

    def _refusing_step(self, name: str) -> str | None:
        """For a limited user, what refuses the model: the platform step, else the deciding source."""
        if self.is_unlimited("model_access_refusal"):
            return None
        if self.source is DecidingSource.COHORT:
            self.ensure_cohort_known("model_access_refusal")
        if not self._platform_allows(name):
            return _PLATFORM
        return None if self._source_allows(name) else self.source

    def _refusal_cause(self, name: str, unmet: str = "") -> str:
        """Why the model is refused, as a clause following its name; unmet when only the caller's condition fails."""
        step = self._refusing_step(name) if name else None
        if step is None:
            return unmet
        if step == _PLATFORM:
            return self._platform_cause(name)
        if step == DecidingSource.OVERRIDE:
            return f"is not in your personal model list for project '{self.project_name}'"
        if step == DecidingSource.PROJECT:
            return f"is not allowed for project '{self.project_name}'"
        clause = self._router_refusal_clause(name)
        return f"{_COHORT_CAUSE}: {clause}" if clause else _COHORT_CAUSE

    def _platform_cause(self, name: str) -> str:
        if dead := self._dead_router_models(name):
            return f"cannot be used because these models are disabled or no longer available: {', '.join(dead)}"
        return "is disabled or no longer available"

    def _cohort_router_refusals(self, require: Callable[[str], bool] | None) -> str:
        """Why the cohort's routers are refused, for routers that only the cohort's router rule blocks."""
        cohort = self._cohort_list("model_access_refusal")
        passing = [n for n in sorted(cohort) if self._platform_allows(n) and (require is None or require(n))]
        return ". ".join(filter(None, map(self._router_refusal_reason, passing)))

    def _refusal(
        self, model: str, require: Callable[[str], bool] | None = None, unmet: str = ""
    ) -> ModelAvailabilityException:
        allowed = [name for name in self._catalog_order() if self._allows(name)]
        limited = not self.is_unlimited("model_access_refusal")
        if not allowed and limited:
            return self._nothing_allowed(reason=self._router_refusal_reason(model), require=require)
        logger.info(
            f"model_availability_event=validation_blocked project={self.project_name!r} model={model!r} "
            f"cohort_limited={limited}"
        )
        cause = self._refusal_cause(model, unmet) if limited else ""
        if not cause or self._refusing_step(model) == DecidingSource.PROJECT:
            details = f"Model '{model}' is not allowed. Available models: {', '.join(allowed) or 'none'}"
        else:
            details = f"Available models: {capped_names(allowed) or 'none'}"
        return ModelNotWhitelistedException(model, self.project_name or "", details=details, cause=cause)

    def _nothing_allowed(
        self,
        unselectable: Iterable[str] = (),
        *,
        reason: str = "",
        require: Callable[[str], bool] | None = None,
    ) -> NoAllowedModelException:
        empty = False
        if self.source is DecidingSource.COHORT:
            empty = not self._cohort_list("model_access_refusal")
            reason = reason or self._cohort_router_refusals(require)
        elif self.source is DecidingSource.PROJECT:
            empty = self._limited_policy.mode == PolicyMode.DENY_ALL
        return NoAllowedModelException(
            self.source,
            project_name=self.project_name or "",
            empty=empty,
            unselectable=unselectable,
            reason=reason,
        )

    def _report_fallback(self, requested: str, chosen: str, context: str, unmet: str = "") -> None:
        reason = ""
        if not self.is_unlimited(context):
            reason = self._router_refusal_reason(requested) or self._refusal_cause(requested, unmet)
        logger.info(
            f"model_availability_event=fallback_applied project={self.project_name!r} "
            f"requested_model={requested!r} fallback_model={chosen!r} context={context!r}"
            + (f" reason={reason!r}" if reason else "")
        )
        BaseMonitoringService.send_count_metric(
            name=MODEL_AVAILABILITY_FALLBACKS_TOTAL_METRIC,
            attributes={MetricsAttributes.PROJECT: self.project_name, MetricsAttributes.LLM_MODEL: requested},
        )
