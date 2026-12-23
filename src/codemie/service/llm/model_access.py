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

"""Which models a user may use in a project, decided in one place: platform, then cohort, then project.

1. Platform: a model disabled for execution (llm_service.is_disabled_for_execution) is not allowed.
2. Cohort: the user's cohort list (model_access_context.cohort_list), matched through model_aliases; a
   router (Switchyard or LiteLLM auto-router) passes when its own name is in the list and every model it
   can call, its classifier included, passes the platform and cohort steps.
3. Project: the user's personal override list when one exists, else the project list (ProjectModelPolicy),
   each under its existing flag and None/[] semantics. The override replaces the project list.

When the cohort step does not apply (flag off, no identity, failed read, no limited cohort) every answer is
the one the project policy and the override give today, the platform step included: the platform-disabled
check stays where it is today (model lookup and resolve_disabled_model), so it is not added here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from functools import cached_property
from typing import TYPE_CHECKING, NamedTuple

from codemie.configs import logger
from codemie.configs.customer_config import customer_config
from codemie.core.exceptions import (
    ModelAvailabilityException,
    ModelNotWhitelistedException,
    NoCommonModelException,
    capped_names,
)
from codemie.service.catalog_helpers import catalog_base_name, catalog_entry, model_aliases, model_in_override
from codemie.service.llm.model_access_context import cohort_defaults, cohort_list
from codemie.service.llm.model_availability_service import (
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

    # ---- the three steps -------------------------------------------------------------------------------

    def _cohort_list(self, call_site: str) -> frozenset[str] | None:
        """Read once per instance; model_access_context memoises it per scope as well."""
        if self._cohort is _UNREAD:
            self._cohort = cohort_list(call_site)
        return self._cohort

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

    def _platform_allows(self, name: str) -> bool:
        """A live model: in the catalog or an enabled router, and not disabled. A name removed from the catalog
        fails here, so it goes through the fallback chain instead of a provider's unchecked default."""
        known = catalog_entry(name, self._catalog) is not None or name in self._routers
        return known and not _llm_service().is_disabled_for_execution(name, self._catalog)

    @staticmethod
    def _in_cohort(cohort: frozenset[str], name: str) -> bool:
        return not model_aliases(name).isdisjoint(cohort)

    def _cohort_allows(self, cohort: frozenset[str], name: str) -> bool:
        models = self._router_models(name)
        if models is None:
            return self._in_cohort(cohort, name)
        return (
            self._in_cohort(cohort, name)
            and models.tiers is not None
            and not self._blocked_router_models(cohort, models)
        )

    def _router_models(self, name: str) -> RouterModels | None:
        """The models a Switchyard or LiteLLM auto-router can call; None for a name that is not a router."""
        router = self._routers.get(name)
        return router_models(router, None if router is not None else catalog_entry(name, self._catalog))

    def _blocked_router_models(self, cohort: frozenset[str], models: RouterModels) -> list[str]:
        """The router's models that fail the platform or cohort step."""
        return [n for n in models.called() if not (self._platform_allows(n) and self._in_cohort(cohort, n))]

    def _project_allows(self, *names: str) -> bool:
        """The project step: the personal override when one exists, else the project policy."""
        if self._override is not None:
            return any(model_in_override(self._override.allowed_models, *model_aliases(n)) for n in names)
        return self._membership_policy.allows(*names)

    def _allows(self, *names: str | None, call_site: str = "model_access") -> bool:
        names = tuple(n for n in names if n)
        if not names:
            return False
        cohort = self._cohort_list(call_site)
        if cohort is None:
            return self._project_allows(*names)
        return (
            self._platform_allows(names[0])
            and any(self._cohort_allows(cohort, n) for n in names)
            and self._project_allows(*names)
        )

    # ---- public API ------------------------------------------------------------------------------------

    def allows(self, model: str | None) -> bool:
        """Whether the model passes every step that applies."""
        return self._allows(model)

    def filter(self, models: list[LLMModel]) -> list[LLMModel]:
        """The models that pass every step, matched by base_name or deployment_name."""
        return [m for m in models if self._allows(m.base_name, m.deployment_name, call_site="model_access_filter")]

    def is_router(self, name: str | None) -> bool:
        """Whether the name is an enabled Switchyard router (a virtual model) rather than a deployment."""
        return bool(name) and name in self._routers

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
    ) -> str:
        """The first allowed candidate, else override default (when an override exists), project default,
        platform default, under a cohort limit each cohort's default in cohort order, then the first allowed
        model in catalog order, each taken only if allowed.

        A candidate keeps the name it was given; a fallback is returned as a base name. A substitution is
        logged and counted. Raises NoCommonModelException when no model is allowed at all, and
        ModelNotWhitelistedException naming the allowed models when require rejects every one of them.
        """
        present = [c for c in candidates if c]
        requested = present[0] if present else ""
        if self._cohort_list(context) is None:
            # Today's resolution reports its own substitution.
            resolved = self._choose_unlimited(present, context)
            if require is None or (resolved and require(resolved)):
                return resolved
            requested = resolved
            chosen = next((n for n in self._catalog_order() if self._allows(n) and require(n)), None)
        else:
            chosen = self._choose_limited(present, require)
        if chosen is None:
            raise self._refusal(requested, require)
        if requested and chosen != requested:
            self._report_fallback(requested, chosen, context)
        return chosen

    def choose_for_new_work(self, requested: str | None, *, context: str, selectable: Callable[[str], bool]) -> str:
        """choose, where a replacement must also be selectable for new work; the requested model is kept as is.

        Under a cohort limit, raises NoCommonModelException naming the allowed but unselectable models when no
        replacement is left."""
        try:
            return self.choose([requested], context=context, require=lambda n: n == requested or selectable(n))
        except ModelNotWhitelistedException:
            cohort = self._cohort_list(context)
            if cohort is None:
                raise
            unselectable = [name for name in self._catalog_order() if self._allows(name)]
            reason = self._router_refusal_reason(requested)
            raise self._no_common_model(cohort, unselectable, reason=reason, require=selectable) from None

    def check(self, model: str) -> None:
        """Refuse a model that does not pass every step. Never substitutes."""
        if not self._allows(model):
            raise self._refusal(model)
        logger.info(f"model_availability_event=validation_allowed project={self.project_name!r} model={model!r}")

    def substitution_reason(self, configured: str, chosen: str) -> str:
        """For display: why the configured model was replaced; only a cohort refusal has its own wording."""
        step = self._refusing_step(configured)
        if step == "platform":
            return "The configured model is disabled. An available fallback is used."
        if step != "cohort":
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

    # ---- the cohort-limited chain -----------------------------------------------------------------------

    def _choose_limited(self, present: list[str], require: Callable[[str], bool] | None) -> str | None:
        def usable(name: str | None) -> bool:
            return bool(name) and self._allows(name) and (require is None or require(name))

        chosen = next((c for c in present if usable(c)), None)
        if chosen is not None:
            return chosen
        return next((name for name in map(catalog_base_name, self._fallback_chain()) if usable(name)), None)

    def _fallback_chain(self) -> Iterable[str | None]:
        if self._override is not None:
            yield self._override.default_model
        yield self._membership_policy.default_model
        yield self._platform_default()
        if self._cohort_list("model_access") is not None:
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
        """Why the cohort step rejects a router: whether its own name is missing from the cohort, and its models
        the cohort does not allow; None when the name is not a router or the cohort step passes it."""
        cohort = self._cohort_list("model_access_refusal")
        models = self._router_models(name) if name and cohort is not None else None
        if models is None:
            return None
        not_selected = not self._in_cohort(cohort, name)
        blocked = [
            f"{m} (classifier)" if m == models.classifier else m for m in self._blocked_router_models(cohort, models)
        ]
        if not (not_selected or blocked):
            return None
        return not_selected, _and_join(blocked)

    def _router_refusal_reason(self, name: str | None) -> str:
        """The router refusal as a sentence naming the router; empty when the cohort step passes it."""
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
        """Under a cohort limit, the first step that refuses the model: "platform", "cohort" or "project"."""
        cohort = self._cohort_list("model_access_refusal")
        if cohort is None:
            return None
        if not self._platform_allows(name):
            return "platform"
        if not self._cohort_allows(cohort, name):
            return "cohort"
        return "project" if not self._project_allows(name) else None

    def _cohort_router_refusals(self, cohort: frozenset[str], require: Callable[[str], bool] | None) -> str:
        """Why the cohort's routers are refused, for routers that only the cohort's router rule blocks."""
        passing = [
            n
            for n in sorted(cohort)
            if self._platform_allows(n) and self._project_allows(n) and (require is None or require(n))
        ]
        return ". ".join(filter(None, map(self._router_refusal_reason, passing)))

    def _refusal(self, model: str, require: Callable[[str], bool] | None = None) -> ModelAvailabilityException:
        allowed = [name for name in self._catalog_order() if self._allows(name)]
        cohort = self._cohort_list("model_access_refusal")
        if not allowed and cohort is not None:
            return self._no_common_model(cohort, reason=self._router_refusal_reason(model), require=require)
        logger.info(
            f"model_availability_event=validation_blocked project={self.project_name!r} model={model!r} "
            f"cohort_limited={cohort is not None}"
        )
        if self._refusing_step(model) != "cohort":
            return ModelNotWhitelistedException(
                model,
                self.project_name or "",
                details=f"Model '{model}' is not allowed. Available models: {', '.join(allowed) or 'none'}",
            )
        clause = self._router_refusal_clause(model)
        return ModelNotWhitelistedException(
            model,
            self.project_name or "",
            details=f"Available models: {capped_names(allowed) or 'none'}",
            cause=f"{_COHORT_CAUSE}: {clause}" if clause else _COHORT_CAUSE,
        )

    def _no_common_model(
        self,
        cohort: frozenset[str],
        unselectable: Iterable[str] = (),
        *,
        reason: str = "",
        require: Callable[[str], bool] | None = None,
    ) -> NoCommonModelException:
        reason = reason or self._cohort_router_refusals(cohort, require)
        if self._override is not None:
            other_list, other = "personal override", self._override.allowed_models
        else:
            policy = self._membership_policy
            other_list = "project"
            other = None if policy.mode == PolicyMode.UNRESTRICTED else policy.allowed_models
        return NoCommonModelException(
            cohort,
            other,
            other_list=other_list,
            project_name=self.project_name or "",
            unselectable=unselectable,
            reason=reason,
        )

    def _report_fallback(self, requested: str, chosen: str, context: str) -> None:
        reason = self._router_refusal_reason(requested)
        logger.info(
            f"model_availability_event=fallback_applied project={self.project_name!r} "
            f"requested_model={requested!r} fallback_model={chosen!r} context={context!r}"
            + (f" reason={reason!r}" if reason else "")
        )
        BaseMonitoringService.send_count_metric(
            name=MODEL_AVAILABILITY_FALLBACKS_TOTAL_METRIC,
            attributes={MetricsAttributes.PROJECT: self.project_name, MetricsAttributes.LLM_MODEL: requested},
        )
