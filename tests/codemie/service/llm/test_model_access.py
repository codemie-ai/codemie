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

"""ModelAccess: the platform step, then the one source that decides for a limited user, and one swap chain."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from codemie.configs.llm_config import LiteLLMRouterConfig, LLMModel, ModelStatus, RouterTier, RouterTiers
from codemie.core.exceptions import (
    CohortAccessUnavailableException,
    ModelNotWhitelistedException,
    NoAllowedModelException,
)
from codemie.service.llm.model_access import DecidingSource, ModelAccess
from codemie.service.llm.model_availability_service import ModelAvailabilityService, ProjectModelPolicy
from codemie.service.llm_service.llm_service import LLMService, llm_service
from codemie.service.monitoring.metrics_constants import MODEL_AVAILABILITY_FALLBACKS_TOTAL_METRIC

MODULE = "codemie.service.llm.model_access"
MAS = "codemie.service.llm.model_availability_service"


def _model(name: str, status: ModelStatus = ModelStatus.ENABLED) -> LLMModel:
    return LLMModel(base_name=name, deployment_name=f"{name}-dep", enabled=True, status=status)


def _auto_router(name: str, tiers: tuple[str, str, str, str] | None, classifier: str | None = None) -> LLMModel:
    declared = None
    if tiers is not None:
        simple, medium, complex_, reasoning = (RouterTier(model=t) for t in tiers)
        declared = RouterTiers(simple=simple, medium=medium, complex=complex_, reasoning=reasoning)
    router = LiteLLMRouterConfig(tiers=declared, classifier_model=classifier)
    return _model(name).model_copy(update={"litellm_router": router})


CATALOG = [
    _model("haiku"),
    _model("sonnet"),
    _model("opus"),
    _model("gpt"),
    _model("old", ModelStatus.DISABLED),
    _auto_router("auto", ("haiku", "haiku", "sonnet", "sonnet")),
    _auto_router("auto-judged", ("haiku", "haiku", "sonnet", "sonnet"), classifier="gpt"),
    _auto_router("auto-unknown", None),
]


def _router(name: str, capable: str, efficient: str, classifier: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        base_name=name,
        enabled=True,
        switchyard=SimpleNamespace(capable_model=capable, efficient_model=efficient, classifier_model=classifier),
    )


ROUTERS = [
    _router("sy", "sonnet", "haiku"),
    _router("sy2", "opus", "haiku"),
    _router("sy-judged", "sonnet", "haiku", classifier="gpt"),
    _router("sy-judged-old", "sonnet", "haiku", classifier="old"),
]


def _app(allowed: list[str] | None, default: str | None, name: str = "proj") -> MagicMock:
    app = MagicMock()
    app.id = name
    app.name = name
    app.allowed_models = allowed
    app.default_model = default
    return app


def _override(allowed: list[str], default: str | None) -> MagicMock:
    override = MagicMock()
    override.allowed_models = allowed
    override.default_model = default
    return override


class Env:
    def __init__(
        self,
        cohort: MagicMock,
        defaults: MagicMock,
        override: MagicMock,
        metric: MagicMock,
        platform_default: PropertyMock,
        access: MagicMock,
        flags: set[str],
    ):
        self.cohort = cohort
        self.defaults = defaults
        self.override = override
        self.metric = metric
        self.platform_default = platform_default
        self.access = access
        self.flags = flags


@pytest.fixture
def env() -> Iterator[Env]:
    flags = {"projectModelOverride", "userModelOverride"}
    with (
        patch(f"{MODULE}.customer_config") as cfg,
        patch(f"{MAS}.customer_config") as mas_cfg,
        patch(f"{MODULE}.cohort_list", return_value=None) as cohort,
        patch(f"{MODULE}.cohort_defaults", return_value=()) as defaults,
        patch(f"{MODULE}.load_user_override", return_value=None) as override,
        patch(f"{MAS}.load_user_override", new=override),
        patch(f"{MODULE}.has_project_access", return_value=True) as access,
        patch(f"{MODULE}.BaseMonitoringService.send_count_metric") as metric,
        patch.object(llm_service, "get_all_llm_model_info", return_value=CATALOG),
        patch.object(llm_service, "get_llm_routers", return_value=ROUTERS),
        patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="gpt") as default,
    ):
        cfg.is_feature_enabled.side_effect = flags.__contains__
        mas_cfg.is_feature_enabled.side_effect = flags.__contains__
        yield Env(cohort, defaults, override, metric, default, access, flags)


def _fallback_metrics(metric: MagicMock) -> list[dict]:
    return [
        c.kwargs["attributes"]
        for c in metric.call_args_list
        if c.kwargs["name"] == MODEL_AVAILABILITY_FALLBACKS_TOTAL_METRIC
    ]


class TestRemovedModels:
    """A name the catalog no longer has must not pass the platform step under a cohort limit, so it falls back
    through the combined chain rather than reaching a provider whose own default skips the cohort."""

    def test_a_removed_model_still_in_the_cohort_list_is_not_allowed(self, env):
        env.cohort.return_value = frozenset({"retired", "haiku"})
        access = ModelAccess.for_user("u1", None)

        assert access.allows("retired") is False
        assert access.allows("haiku") is True

    def test_a_removed_model_is_switched_to_a_live_cohort_model(self, env):
        env.cohort.return_value = frozenset({"retired", "haiku"})
        access = ModelAccess.for_user("u1", None)

        assert access.choose(["retired"], context="chat") == "haiku"

    def test_a_removed_model_is_refused_by_check(self, env):
        env.cohort.return_value = frozenset({"retired", "haiku"})
        access = ModelAccess.for_user("u1", None)

        with pytest.raises(ModelNotWhitelistedException):
            access.check("retired")


class TestAllows:
    def test_the_project_list_decides_after_the_platform_step(self, env):
        env.cohort.return_value = frozenset({"old", "sonnet", "gpt"})
        access = ModelAccess.for_user("u1", _app(["old-dep", "sonnet-dep", "opus-dep"], "sonnet-dep"))

        assert access.allows("old") is False  # platform-disabled, though cohort and project list it
        assert access.allows("opus") is True  # project lists it, the cohort does not
        assert access.allows("gpt") is False  # the cohort lists it, the project does not
        assert access.allows("sonnet") is True
        assert access.allows(None) is False

    def test_the_override_decides_alone(self, env):
        env.cohort.return_value = frozenset({"sonnet", "haiku"})
        env.override.return_value = _override(["opus", "sonnet"], "opus")
        access = ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep"))

        assert access.allows("sonnet") is True
        assert access.allows("haiku") is False  # the override replaces the project list
        assert access.allows("opus") is True  # the cohort does not list it

    @pytest.mark.parametrize(("cohort", "model"), [({"sonnet-dep"}, "sonnet"), ({"sonnet"}, "sonnet-dep")])
    def test_cohort_list_matched_through_aliases(self, env, cohort, model):
        env.cohort.return_value = frozenset(cohort)
        assert ModelAccess.for_user("u1", None).allows(model) is True

    def test_cohort_list_read_once_per_instance(self, env):
        env.cohort.return_value = frozenset({"sonnet"})
        access = ModelAccess.for_user("u1", None)
        access.allows("sonnet")
        access.allows("opus")
        access.choose(["opus"], context="t")
        assert env.cohort.call_count == 1

    def test_filter_keeps_allowed_models(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "old"})
        access = ModelAccess.for_user("u1", _app(["haiku-dep", "old-dep", "gpt-dep"], "haiku-dep"))
        assert [m.base_name for m in access.filter(CATALOG)] == ["haiku", "gpt"]


class TestRouters:
    @pytest.mark.parametrize(
        ("router", "cohort", "allowed"),
        [
            pytest.param("sy", {"sy", "haiku", "sonnet"}, True, id="switchyard-without-classifier"),
            pytest.param("sy", {"haiku", "sonnet"}, False, id="switchyard-models-ticked-without-the-router"),
            pytest.param("sy", {"sy"}, False, id="switchyard-ticked-without-its-models"),
            pytest.param("sy2", {"sy2", "haiku", "sonnet"}, False, id="switchyard-tier-missing"),
            pytest.param(
                "sy-judged", {"sy-judged", "haiku", "sonnet", "gpt"}, True, id="switchyard-classifier-allowed"
            ),
            pytest.param("sy-judged", {"sy-judged", "haiku", "sonnet"}, False, id="switchyard-classifier-missing"),
            pytest.param(
                "sy-judged-old", {"sy-judged-old", "haiku", "sonnet", "old"}, False, id="switchyard-classifier-disabled"
            ),
            pytest.param("auto", {"auto", "haiku", "sonnet"}, True, id="auto-without-classifier"),
            pytest.param("auto", {"auto-dep", "haiku", "sonnet"}, True, id="auto-ticked-by-its-deployment-name"),
            pytest.param("auto", {"haiku", "sonnet"}, False, id="auto-models-ticked-without-the-router"),
            pytest.param("auto", {"auto"}, False, id="auto-ticked-without-its-models"),
            pytest.param("auto", {"auto", "haiku"}, False, id="auto-tier-missing"),
            pytest.param("auto-judged", {"auto-judged", "haiku", "sonnet", "gpt"}, True, id="auto-classifier-allowed"),
            pytest.param("auto-judged", {"auto-judged", "haiku", "sonnet"}, False, id="auto-classifier-missing"),
            pytest.param("auto-unknown", {"auto-unknown", "haiku", "sonnet"}, False, id="auto-tiers-unknown"),
        ],
    )
    def test_router_allowed_only_when_it_and_every_model_it_calls_are(self, env, router, cohort, allowed):
        env.cohort.return_value = frozenset(cohort)
        assert ModelAccess.for_user("u1", None).allows(router) is allowed

    def test_project_judges_a_router_by_its_own_name(self, env):
        env.cohort.return_value = frozenset({"sy", "sy-judged", "auto", "auto-judged", "haiku", "sonnet", "gpt"})
        access = ModelAccess.for_user("u1", _app(["sy-judged", "auto-judged"], None))
        assert access.allows("sy-judged") is True
        assert access.allows("auto-judged") is True
        assert access.allows("sy") is False
        assert access.allows("auto") is False

    def test_router_with_one_model_outside_cohort_is_swapped(self, env):
        env.cohort.return_value = frozenset({"sy2", "haiku", "sonnet"})
        env.platform_default.return_value = "sonnet"
        assert ModelAccess.for_user("u1", None).choose(["sy2"], context="t") == "sonnet"

    def test_router_with_a_classifier_outside_cohort_is_swapped_and_the_reason_logged(self, env):
        env.cohort.return_value = frozenset({"sy-judged", "haiku", "sonnet"})
        with patch(f"{MODULE}.logger") as log:
            chosen = ModelAccess.for_user("u1", None).choose(["sy-judged"], context="t")

        assert chosen == "haiku"
        log.info.assert_called_once_with(
            "model_availability_event=fallback_applied project=None requested_model='sy-judged' "
            "fallback_model='haiku' context='t' "
            "reason=\"Router 'sy-judged' uses gpt (classifier), which your cohort does not allow\""
        )

    def test_router_not_ticked_is_swapped_and_the_reason_logged(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        with patch(f"{MODULE}.logger") as log:
            chosen = ModelAccess.for_user("u1", None).choose(["sy"], context="t")

        assert chosen == "haiku"
        log.info.assert_called_once_with(
            "model_availability_event=fallback_applied project=None requested_model='sy' "
            "fallback_model='haiku' context='t' reason=\"Router 'sy' is not selected in your cohort\""
        )

    @pytest.mark.parametrize("router", ["sy2", "sy-judged", "auto", "auto-judged", "auto-unknown"])
    def test_router_allowed_without_cohort(self, env, router):
        assert ModelAccess.for_user("u1", None).allows(router) is True


class TestChoose:
    def test_allowed_pick_kept(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        assert ModelAccess.for_user("u1", None).choose(["sonnet"], context="t") == "sonnet"
        assert _fallback_metrics(env.metric) == []

    def test_disallowed_pick_swapped_and_reported(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        access = ModelAccess.for_user("u1", _app(None, "sonnet-dep"))

        assert access.choose(["opus"], context="t") == "sonnet"
        assert _fallback_metrics(env.metric) == [{"project": "proj", "llm_model": "opus"}]

    def test_first_allowed_candidate_wins(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        assert ModelAccess.for_user("u1", None).choose([None, "opus", "haiku"], context="t") == "haiku"

    def test_override_default_outside_the_cohort_is_taken(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.override.return_value = _override(["opus", "haiku", "sonnet"], "opus")
        access = ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep"))
        assert access.choose(["gpt"], context="t") == "opus"

    def test_then_platform_default(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.override.return_value = _override(["old", "haiku", "sonnet"], "old")
        env.platform_default.return_value = "sonnet"
        access = ModelAccess.for_user("u1", _app(["gpt-dep"], "gpt-dep"))
        assert access.choose(["gpt"], context="t") == "sonnet"

    def test_then_first_allowed_in_catalog_order(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.override.return_value = _override(["old", "sonnet", "haiku"], "old")
        access = ModelAccess.for_user("u1", _app(["gpt-dep"], "gpt-dep"))
        assert access.choose(["gpt"], context="t") == "haiku"

    def test_override_default_inside_cohort_is_taken(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.override.return_value = _override(["haiku", "sonnet"], "sonnet-dep")
        access = ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep"))
        assert access.choose(["gpt"], context="t") == "sonnet"

    def test_a_model_on_the_project_list_is_kept_outside_the_cohort(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        access = ModelAccess.for_user("u1", _app(["opus-dep", "gpt-dep"], "opus-dep"))

        assert access.choose(["opus"], context="t") == "opus"

    def test_a_model_in_the_override_is_kept_outside_the_cohort(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = _override(["opus"], "opus")

        assert ModelAccess.for_user("u1", _app(None, None)).choose(["opus"], context="t") == "opus"

    def test_require_picks_a_capable_allowed_model(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        access = ModelAccess.for_user("u1", None)
        assert access.choose(["haiku"], context="t", require=lambda m: m == "sonnet") == "sonnet"

    def test_require_with_no_capable_model_raises_naming_allowed(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        access = ModelAccess.for_user("u1", None)
        with pytest.raises(ModelNotWhitelistedException) as exc:
            access.choose(["haiku"], context="t", require=lambda m: m == "opus")
        assert "haiku" in exc.value.details and "sonnet" in exc.value.details

    def test_without_a_cohort_limit_the_condition_is_not_named(self, env):
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", _app(None, None)).choose(
                ["haiku"], context="t", require=lambda _name: False, unmet="cannot call tools"
            )
        assert exc.value.message == "Model 'haiku' is not allowed for project 'proj'"

    def test_supports_tools_reads_the_catalog_and_both_router_models(self, env):
        from codemie.configs.llm_config import LLMFeatures

        no_tools = _model("haiku").model_copy(update={"features": LLMFeatures(tools=False)})
        catalog = [no_tools, _model("sonnet"), _model("opus")]
        with patch.object(llm_service, "get_all_llm_model_info", return_value=catalog):
            access = ModelAccess.for_user("u1", None)
            assert access.supports_tools("sonnet") is True
            assert access.supports_tools("haiku-dep") is False
            assert access.supports_tools("sy") is False  # sonnet + haiku: one tier cannot call tools
            assert access.supports_tools("unknown-model") is True


class TestCohortDefault:
    """The cohort default comes after the platform default and before the first allowed model in catalog order."""

    def test_cohort_default_replaces_the_first_catalog_model(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("opus-dep",)
        access = ModelAccess.for_user("u1", _app(None, "gpt-dep"))

        assert access.choose(["gpt"], context="t") == "opus"

    def test_cohort_default_is_not_used_when_an_override_decides(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("opus-dep",)
        env.override.return_value = _override(["haiku", "sonnet", "opus"], None)
        access = ModelAccess.for_user("u1", _app(None, "gpt-dep"))

        assert access.choose(["gpt"], context="t") == "haiku"

    def test_platform_default_comes_before_the_cohort_default(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("opus-dep",)
        env.platform_default.return_value = "sonnet"

        assert ModelAccess.for_user("u1", None).choose(["gpt"], context="t") == "sonnet"

    def test_project_default_comes_before_the_cohort_default(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("opus-dep",)

        assert ModelAccess.for_user("u1", _app(None, "sonnet-dep")).choose([], context="t") == "sonnet"

    @pytest.mark.parametrize(
        ("allowed", "chosen"),
        [
            pytest.param(["haiku-dep", "sonnet-dep"], "haiku", id="the-list-decides"),
            pytest.param(None, "opus", id="the-cohorts-decide"),
        ],
    )
    def test_several_cohorts_take_the_first_allowed_default_only_when_they_decide(self, env, allowed, chosen):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("gpt-dep", "opus-dep", "sonnet-dep")
        access = ModelAccess.for_user("u1", _app(allowed, None))

        assert access.choose(["gpt"], context="t") == chosen

    def test_router_default_is_taken_when_it_is_allowed(self, env):
        env.cohort.return_value = frozenset({"sy", "haiku", "sonnet"})
        env.defaults.return_value = ("sy",)

        assert ModelAccess.for_user("u1", None).choose([], context="t") == "sy"

    def test_requested_model_still_wins(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("opus-dep",)

        assert ModelAccess.for_user("u1", None).choose(["sonnet"], context="t") == "sonnet"


class TestCheck:
    def test_allowed_passes(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        ModelAccess.for_user("u1", None).check("haiku")

    def test_disallowed_raises_naming_allowed(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", None).check("opus")
        assert "haiku" in exc.value.details and "sonnet" in exc.value.details

    @pytest.mark.parametrize(
        ("router", "cohort", "text"),
        [
            pytest.param(
                "sy-judged",
                {"sy-judged", "sy", "haiku", "sonnet"},
                "Model 'sy-judged' is not allowed by your cohort: it uses gpt (classifier), which your cohort does "
                "not allow. Available models: haiku, sonnet, sy",
                id="classifier",
            ),
            pytest.param(
                "sy-judged",
                {"sy-judged", "sonnet", "gpt"},
                "Model 'sy-judged' is not allowed by your cohort: it uses haiku, which your cohort does not allow. "
                "Available models: sonnet, gpt",
                id="tier",
            ),
            pytest.param(
                "auto-judged",
                {"auto-judged", "haiku"},
                "Model 'auto-judged' is not allowed by your cohort: it uses sonnet and gpt (classifier), which your "
                "cohort does not allow. Available models: haiku",
                id="tier-and-classifier",
            ),
            pytest.param(
                "sy",
                {"haiku", "sonnet"},
                "Model 'sy' is not allowed by your cohort: the router itself is not selected. "
                "Available models: haiku, sonnet",
                id="router-not-ticked",
            ),
            pytest.param(
                "sy-judged",
                {"haiku", "sonnet"},
                "Model 'sy-judged' is not allowed by your cohort: the router itself is not selected, and it uses gpt "
                "(classifier), which your cohort does not allow. Available models: haiku, sonnet",
                id="router-not-ticked-and-classifier",
            ),
        ],
    )
    def test_refused_router_names_the_models_the_cohort_does_not_allow(self, env, router, cohort, text):
        env.cohort.return_value = frozenset(cohort)
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", None).check(router)
        assert f"{exc.value.message}. {exc.value.details}" == text

    def test_router_refused_only_by_the_project_keeps_the_plain_message(self, env):
        env.cohort.return_value = frozenset({"sy-judged", "haiku", "sonnet", "gpt"})
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep")).check("sy-judged")
        assert exc.value.details == "Model 'sy-judged' is not allowed. Available models: haiku"

    def test_a_router_missing_from_the_project_list_is_switched_to_its_default(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        access = ModelAccess.for_user("u1", _app(["opus-dep"], "opus-dep"))

        assert access.choose(["sy-judged"], context="t") == "opus"

    def test_refused_router_names_its_models_when_nothing_is_allowed(self, env):
        env.cohort.return_value = frozenset({"retired"})
        with pytest.raises(NoAllowedModelException) as exc:
            ModelAccess.for_user("u1", None).choose(["sy-judged"], context="t")
        assert exc.value.details == (
            "Router 'sy-judged' is not selected in your cohort, and it uses sonnet, haiku and gpt (classifier), which "
            "your cohort does not allow. Ask an administrator to update your cohort's models."
        )

    def test_cohort_with_only_a_refused_router_names_that_router(self, env):
        env.cohort.return_value = frozenset({"sy-judged"})
        with pytest.raises(NoAllowedModelException) as exc:
            ModelAccess.for_user("u1", _app(None, None)).choose(["opus"], context="t")
        assert exc.value.details == (
            "Router 'sy-judged' uses sonnet, haiku and gpt (classifier), which your cohort does not allow. "
            "Ask an administrator to update your cohort's models."
        )

    def test_a_cohort_model_missing_from_the_project_list_is_switched_to_its_default(self, env):
        env.cohort.return_value = frozenset({"sy-judged", "opus"})
        access = ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep"))

        assert access.choose(["opus"], context="t") == "haiku"

    def test_cohort_router_the_caller_check_rejects_is_not_blamed(self, env):
        env.cohort.return_value = frozenset({"sy-judged"})
        access = ModelAccess.for_user("u1", _app(None, None))
        with pytest.raises(NoAllowedModelException) as exc:
            access.choose(["opus"], context="t", require=lambda name: name != "sy-judged")
        assert exc.value.details == "Ask an administrator to update your cohort's models."

    @pytest.mark.parametrize(
        ("cohort", "allowed", "model", "message"),
        [
            pytest.param(
                {"haiku", "old"}, None, "old", "Model 'old' is disabled or no longer available", id="platform"
            ),
            pytest.param({"haiku"}, None, "opus", "Model 'opus' is not allowed by your cohort", id="cohort"),
            pytest.param(
                {"haiku", "sonnet", "sy-judged"},
                None,
                "sy-judged",
                "Model 'sy-judged' is not allowed by your cohort: it uses gpt (classifier), which your cohort does "
                "not allow",
                id="cohort-router-rule",
            ),
            pytest.param(
                {"haiku", "opus"}, ["haiku-dep"], "opus", "Model 'opus' is not allowed for project 'proj'", id="project"
            ),
        ],
    )
    def test_refusal_names_the_step_that_refused_the_model(self, env, cohort, allowed, model, message):
        env.cohort.return_value = frozenset(cohort)
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", _app(allowed, None)).check(model)
        assert exc.value.message == message

    def test_refusal_names_at_most_five_available_models(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "gpt", "auto", "sy", "sy-judged"})
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", None).check("opus")
        assert exc.value.details == "Available models: haiku, sonnet, gpt, auto, sy and 1 more"

    def test_refusal_says_once_which_models_are_available(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", None).check("opus")
        assert exc.value.details == "Available models: haiku, sonnet"

    def test_cohorts_sharing_no_model_say_so(self, env):
        env.cohort.return_value = frozenset()
        with pytest.raises(NoAllowedModelException) as exc:
            ModelAccess.for_user("u1", None).choose(["opus"], context="t")
        assert (exc.value.message, exc.value.details) == (
            "Your cohorts' model lists have no model in common",
            "Ask an administrator to align the cohorts' model lists.",
        )

    def test_a_model_on_the_project_list_passes_outside_the_cohort(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        ModelAccess.for_user("u1", _app(["opus-dep"], "opus-dep")).check("opus")

    @pytest.mark.parametrize(
        ("allowed", "message"),
        [
            pytest.param([], "Project 'proj' allows no models: its model list is empty", id="empty"),
            pytest.param(
                ["old-dep", "retired"],
                "Project 'proj' allows no models: every model on its list is disabled or no longer available",
                id="no-live-model",
            ),
        ],
    )
    def test_a_project_list_without_a_usable_model_blocks_every_model(self, env, allowed, message):
        env.cohort.return_value = frozenset({"haiku"})
        with pytest.raises(NoAllowedModelException) as exc:
            ModelAccess.for_user("u1", _app(allowed, None)).check("haiku")

        assert (exc.value.code, exc.value.source, exc.value.message, exc.value.details) == (
            400,
            "project",
            message,
            "Ask a project administrator to update the project's model list.",
        )

    @pytest.mark.parametrize(
        ("allowed", "override", "source", "message", "details"),
        [
            pytest.param(
                ["haiku-dep"],
                None,
                "project",
                "The models of project 'proj' are all deprecated",
                "Deprecated: haiku. Ask a project administrator to update the project's model list.",
                id="project",
            ),
            pytest.param(
                None,
                ["haiku"],
                "override",
                "Your personal models in project 'proj' are all deprecated",
                "Deprecated: haiku. Ask a project administrator to update your personal model list.",
                id="override",
            ),
            pytest.param(
                None,
                None,
                "cohort",
                "Your cohort's models are all deprecated",
                "Deprecated: haiku. Ask an administrator to update your cohort's models.",
                id="cohort",
            ),
        ],
    )
    def test_only_deprecated_models_left_names_whose_list_it_is(self, env, allowed, override, source, message, details):
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = override and _override(override, None)
        access = ModelAccess.for_user("u1", _app(allowed, None))
        with pytest.raises(NoAllowedModelException) as exc:
            access.choose_for_new_work("gpt", context="t", selectable=lambda name: name != "haiku")

        assert (exc.value.source, exc.value.message, exc.value.details) == (source, message, details)

    def test_a_router_with_dead_models_names_them(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "old", "sy-judged-old"})
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", None).check("sy-judged-old")

        assert exc.value.message == (
            "Model 'sy-judged-old' cannot be used because these models are disabled or no longer available: old"
        )

    def test_a_model_missing_from_the_override_names_the_personal_list(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = _override(["opus"], "opus")
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep")).check("haiku")

        assert (exc.value.message, exc.value.details) == (
            "Model 'haiku' is not in your personal model list for project 'proj'",
            "Available models: opus",
        )

    def test_a_model_that_fails_only_the_callers_condition_names_it(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        with pytest.raises(ModelNotWhitelistedException) as exc:
            ModelAccess.for_user("u1", None).choose(
                ["haiku"], context="t", require=lambda _name: False, unmet="cannot call tools"
            )

        assert exc.value.message == "Model 'haiku' cannot call tools"


class TestSubstitutionReason:
    @pytest.mark.parametrize(
        ("cohort", "allowed", "configured", "reason"),
        [
            pytest.param(
                {"haiku", "old"},
                None,
                "old",
                "The configured model is disabled. An available fallback is used.",
                id="platform",
            ),
            pytest.param(
                {"haiku"},
                None,
                "opus",
                "The configured model is not allowed by your cohort. An available fallback is used.",
                id="cohort",
            ),
            pytest.param(
                {"haiku", "sonnet", "sy-judged"},
                None,
                "sy-judged",
                "The configured model is not allowed by your cohort. An available fallback is used.",
                id="cohort-router-rule",
            ),
            pytest.param(
                {"haiku", "opus"},
                ["haiku-dep"],
                "opus",
                "The configured model is not available in this project. An available project fallback is used.",
                id="project",
            ),
        ],
    )
    def test_names_the_source_that_refused_the_configured_model(self, env, cohort, allowed, configured, reason):
        env.cohort.return_value = frozenset(cohort)
        access = ModelAccess.for_user("u1", _app(allowed, None))
        assert access.substitution_reason(configured, "haiku") == reason

    def test_names_the_personal_list_when_it_decides(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = _override(["haiku"], "haiku")
        access = ModelAccess.for_user("u1", _app(None, None))
        assert access.substitution_reason("opus", "haiku") == (
            "The configured model is not in your personal model list for this project. An available fallback is used."
        )

    def test_names_the_cohort_default_when_it_replaces_the_model(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.defaults.return_value = ("sonnet",)
        access = ModelAccess.for_user("u1", _app(None, None))
        assert access.substitution_reason("opus", "sonnet") == (
            "The configured model is not allowed by your cohort. Your cohort's default model is used."
        )


class TestDecidingSource:
    """The first source that exists decides alone: override, project list, cohort."""

    @pytest.mark.parametrize(
        ("flags", "source", "model"),
        [
            pytest.param({"projectModelOverride", "userModelOverride"}, "override", "sonnet", id="both"),
            pytest.param({"projectModelOverride"}, "project", "opus", id="project-lists-only"),
            pytest.param({"userModelOverride"}, "override", "sonnet", id="overrides-only"),
            pytest.param(set(), "cohort", "haiku", id="neither"),
        ],
    )
    def test_the_flags_select_the_sources(self, env, flags, source, model):
        env.flags.intersection_update(flags)
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = _override(["sonnet"], "sonnet")
        access = ModelAccess.for_user("u1", _app(["opus-dep"], "opus-dep"))

        assert access.source == source
        assert [m.base_name for m in access.filter(CATALOG[:4])] == [model]
        assert access.choose(["gpt"], context="t") == model

    def test_without_an_override_the_project_list_decides(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        assert ModelAccess.for_user("u1", _app(["opus-dep"], None)).source is DecidingSource.PROJECT

    def test_overrides_alone_ignore_the_stored_project_list_and_default(self, env):
        env.flags.discard("projectModelOverride")
        env.cohort.return_value = frozenset({"haiku", "opus"})
        access = ModelAccess.for_user("u1", _app(["opus-dep"], "opus-dep"))

        assert access.source is DecidingSource.COHORT
        assert access.choose(["gpt"], context="t") == "haiku"

    def test_without_project_access_the_cohort_decides(self, env):
        env.access.return_value = False
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = _override(["sonnet"], "sonnet")
        access = ModelAccess.for_user("u1", _app(["opus-dep"], "opus-dep"))

        assert access.source is DecidingSource.COHORT
        assert [m.base_name for m in access.filter(CATALOG[:4])] == ["haiku"]
        env.access.assert_called_once_with("u1", "proj")

    @pytest.mark.parametrize("allowed", [None, ["sonnet-dep"]], ids=["no_list", "list"])
    def test_the_default_of_a_project_without_access_is_ignored(self, env, allowed):
        env.access.return_value = False
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.platform_default.return_value = "haiku"
        access = ModelAccess.for_user("u1", _app(allowed, "sonnet-dep"))

        assert access.choose(["opus"], context="t") == "haiku"
        assert access.default_order()[0] == "haiku"

    def test_the_settings_of_a_project_without_access_are_not_read(self, env):
        env.access.return_value = False
        env.cohort.return_value = frozenset({"haiku"})
        with patch(f"{MAS}.Application.get_by_id", side_effect=RuntimeError("db down")):
            assert ModelAccess.for_user("u1", "proj").choose(["opus"], context="t") == "haiku"

    def test_without_the_model_list_features_access_is_not_read(self, env):
        env.flags.clear()
        env.cohort.return_value = frozenset({"haiku"})

        assert ModelAccess.for_user("u1", _app(["opus-dep"], None)).allows("haiku") is True
        env.access.assert_not_called()

    def test_without_a_project_access_is_not_read(self, env):
        env.cohort.return_value = frozenset({"haiku"})

        assert ModelAccess.for_user("u1", None).source is DecidingSource.COHORT
        env.access.assert_not_called()

    @pytest.mark.parametrize("dead", ["retired", "old", "sy-judged-old"])
    @pytest.mark.parametrize(
        ("allowed", "source", "model"), [(["opus-dep"], "project", "opus"), (None, "cohort", "haiku")]
    )
    def test_an_override_without_a_live_model_is_ignored(self, env, dead, allowed, source, model):
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = _override([dead], dead)
        access = ModelAccess.for_user("u1", _app(allowed, None))

        assert access.source == source
        assert access.choose(["gpt"], context="t") == model

    def test_the_next_default_is_used_when_the_lists_default_was_disabled(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        access = ModelAccess.for_user("u1", _app(["old-dep", "opus-dep", "sonnet-dep"], "old-dep"))

        assert access.choose(["haiku"], context="t") == "sonnet"

    @pytest.mark.parametrize("model", ["sonnet", "sonnet-dep", "auto"])
    def test_a_list_of_deployment_names_matches_the_requested_name(self, env, model):
        env.cohort.return_value = frozenset({"haiku"})
        access = ModelAccess.for_user("u1", _app(["sonnet-dep", "auto-dep"], "sonnet-dep"))

        assert access.choose([model], context="t") == model

    @pytest.mark.parametrize("router", ["sy2", "sy-judged", "auto", "auto-judged", "auto-unknown"])
    @pytest.mark.parametrize("listed_in", ["project", "override"])
    def test_a_listed_router_needs_only_its_own_name(self, env, router, listed_in):
        env.cohort.return_value = frozenset({"haiku"})
        if listed_in == "override":
            env.override.return_value = _override([router], None)
        access = ModelAccess.for_user("u1", _app([router] if listed_in == "project" else ["haiku-dep"], None))

        assert access.allows(router) is True

    @pytest.mark.parametrize(
        "router",
        [
            pytest.param(_auto_router("dead", ("haiku", "haiku", "sonnet", "old")), id="tier"),
            pytest.param(_auto_router("dead", ("haiku", "haiku", "sonnet", "sonnet"), "old"), id="classifier"),
            pytest.param(_auto_router("dead", ("haiku", "haiku", "sonnet", "retired")), id="removed-tier"),
        ],
    )
    def test_a_listed_router_that_calls_a_dead_model_is_refused(self, env, router):
        env.cohort.return_value = frozenset({"haiku"})
        with patch.object(llm_service, "get_all_llm_model_info", return_value=[*CATALOG, router]):
            assert ModelAccess.for_user("u1", _app(["dead", "haiku-dep"], None)).allows("dead") is False


class TestUnreadableSources:
    @pytest.mark.parametrize(
        ("unreadable", "what"),
        [("access", "project access"), ("override", "personal model list"), ("list", "project model list")],
    )
    def test_a_failed_read_is_a_retryable_error_naming_it(self, env, unreadable, what):
        env.cohort.return_value = frozenset({"haiku"})
        failing = {
            "access": patch.object(env.access, "side_effect", RuntimeError("db down")),
            "override": patch.object(env.override, "side_effect", RuntimeError("db down")),
            "list": patch(f"{MAS}.Application.get_by_id", side_effect=RuntimeError("db down")),
        }
        with failing[unreadable], pytest.raises(CohortAccessUnavailableException) as exc:
            ModelAccess.for_user("u1", "proj").allows("haiku")

        assert (exc.value.code, exc.value.details) == (
            503,
            f"The {what} could not be read. Please try again shortly.",
        )

    def test_without_a_cohort_limit_the_original_error_is_kept(self, env):
        env.override.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError, match="db down"):
            ModelAccess.for_user("u1", _app(None, None)).allows("haiku")

    def test_a_failed_cohort_read_does_not_matter_when_the_list_decides(self, env):
        env.cohort.side_effect = CohortAccessUnavailableException()
        access = ModelAccess.for_user("u1", _app(["opus-dep"], "opus-dep"))

        assert access.is_unlimited("t") is False
        assert access.allows("opus") is True
        assert access.choose(["haiku"], context="t") == "opus"

    def test_a_failed_cohort_read_does_not_matter_when_the_override_decides(self, env):
        env.cohort.side_effect = CohortAccessUnavailableException()
        env.override.return_value = _override(["opus"], None)

        assert ModelAccess.for_user("u1", _app(None, None)).choose(["haiku"], context="t") == "opus"

    @pytest.mark.parametrize("model", ["haiku", "retired"])
    def test_a_failed_cohort_read_is_raised_when_the_cohort_decides(self, env, model):
        failure = CohortAccessUnavailableException()
        env.cohort.side_effect = failure
        access = ModelAccess.for_user("u1", _app(None, None))

        for ask in (
            lambda: access.allows(model),
            lambda: access.choose([model], context="t"),
            lambda: access.ensure_cohort_known("t"),
        ):
            with pytest.raises(CohortAccessUnavailableException) as exc:
                ask()
            assert exc.value is failure

        env.cohort.assert_called_once()

    def test_filtering_the_catalog_reads_a_failing_cohort_once(self, env):
        env.cohort.side_effect = CohortAccessUnavailableException()
        access = ModelAccess.for_user("u1", _app(["opus-dep", "haiku-dep"], None))

        assert [m.base_name for m in access.filter(CATALOG)] == ["haiku", "opus"]
        env.cohort.assert_called_once()

    def test_a_known_cohort_passes_the_check(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        access = ModelAccess.for_user("u1", None)

        access.ensure_cohort_known("t")
        assert access.is_unlimited("t") is False

    def test_no_cohort_limit_is_unlimited(self, env):
        assert ModelAccess.for_user("u1", None).is_unlimited("t") is True


class TestDefaultOrder:
    @pytest.mark.parametrize(
        ("allowed", "override", "first"),
        [
            pytest.param(None, (["haiku"], "sonnet-dep"), ["sonnet", "opus", "gpt", "haiku"], id="override"),
            pytest.param(["haiku-dep"], None, ["opus", "gpt", "haiku", "sonnet"], id="project"),
            pytest.param(None, None, ["opus", "gpt", "auto", "haiku"], id="cohort"),
        ],
    )
    def test_follows_the_deciding_source(self, env, allowed, override, first):
        env.cohort.return_value = frozenset({"haiku"})
        env.defaults.return_value = ("auto-dep",)
        env.override.return_value = override and _override(*override)

        order = ModelAccess.for_user("u1", _app(allowed, "opus-dep")).default_order()

        assert order[:4] == first
        assert sorted(order) == sorted([m.base_name for m in CATALOG] + [r.base_name for r in ROUTERS])


class TestRunsInRouter:
    @pytest.mark.parametrize(
        ("router", "model", "expected"),
        [
            pytest.param("sy", "sonnet-dep", True, id="tier-by-deployment-name"),
            pytest.param("sy-judged", "gpt", True, id="classifier"),
            pytest.param("auto-dep", "haiku", True, id="auto-router"),
            pytest.param("sy", "opus", False, id="foreign-model"),
            pytest.param("sy2", "opus", False, id="router-not-allowed"),
            pytest.param("sonnet", "sonnet", False, id="not-a-router"),
            pytest.param(None, "sonnet", False, id="no-router"),
        ],
    )
    def test_only_a_model_an_allowed_router_calls(self, env, router, model, expected):
        env.cohort.return_value = frozenset({"haiku"})
        access = ModelAccess.for_user("u1", _app(["sy", "sy-judged", "auto-dep", "sonnet-dep"], None))

        assert access.runs_in_router(router, model) is expected


class TestFallbackReason:
    @pytest.mark.parametrize(
        ("allowed", "override", "requested", "reason"),
        [
            pytest.param(None, None, "old", "is disabled or no longer available", id="platform"),
            pytest.param(None, None, "opus", "is not allowed by your cohort", id="cohort"),
            pytest.param(["haiku-dep"], None, "opus", "is not allowed for project 'proj'", id="project"),
            pytest.param(
                None, ["haiku"], "opus", "is not in your personal model list for project 'proj'", id="override"
            ),
        ],
    )
    def test_a_substitution_logs_its_cause(self, env, allowed, override, requested, reason):
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = override and _override(override, None)
        with patch(f"{MODULE}.logger") as log:
            ModelAccess.for_user("u1", _app(allowed, None)).choose([requested], context="t")

        assert log.info.call_args.args[0].endswith(f" reason={reason!r}")

    def test_a_substitution_for_the_callers_condition_logs_it(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        with patch(f"{MODULE}.logger") as log:
            ModelAccess.for_user("u1", None).choose(
                ["haiku"], context="t", require=lambda name: name == "sonnet", unmet="cannot call tools"
            )

        assert log.info.call_args.args[0].endswith(" reason='cannot call tools'")


class TestNoCohortUnchanged:
    """cohort_list None (flag off, no identity, no limited cohort): today's policy and override results."""

    @pytest.mark.parametrize(
        ("allowed", "default", "candidates"),
        [
            (None, None, ["opus"]),
            (None, "sonnet-dep", []),
            (["haiku-dep", "sonnet-dep"], "sonnet-dep", ["opus"]),
            (["haiku-dep", "sonnet-dep"], "sonnet-dep", ["haiku"]),
            (["haiku-dep"], "gpt-dep", ["opus"]),
            (["old-dep"], "old-dep", ["old"]),
        ],
    )
    def test_project_policy(self, env, allowed, default, candidates):
        app = _app(allowed, default)
        access = ModelAccess.for_user("u1", app)
        expected = ProjectModelPolicy.for_project(app).choose(candidates, context="t")
        assert access.choose(candidates, context="t") == expected
        policy = ProjectModelPolicy.for_project(app)
        assert [access.allows(m.base_name) for m in CATALOG] == [policy.allows(m.base_name) for m in CATALOG]

    def test_deny_all_project_raises_as_today(self, env):
        with pytest.raises(ModelNotWhitelistedException):
            ModelAccess.for_user("u1", _app([], "haiku-dep")).choose(["haiku"], context="t")

    def test_no_project_returns_the_pick(self, env):
        assert ModelAccess.for_user("u1", None).choose(["old"], context="t") == "old"
        assert ModelAccess.for_user(None, None).allows("old") is True

    @pytest.mark.parametrize(
        ("override", "requested"),
        [
            (["opus", "haiku"], "opus"),
            (["opus", "haiku"], "gpt"),
            (["opus"], "gpt"),
            (["old"], "old"),
        ],
    )
    def test_override(self, env, override, requested):
        env.override.return_value = _override(override, "haiku" if "haiku" in override else None)
        app = _app(["sonnet-dep"], "sonnet-dep")
        with patch(f"{MAS}.Application.get_by_id", return_value=app):
            expected = ModelAvailabilityService.resolve_user_override_model(requested, "u1", "proj")
            access = ModelAccess.for_user("u1", app)
            assert access.choose([requested], context="t") == expected
        assert access.allows("opus") is ("opus" in override)
        assert access.allows("sonnet") is False

    def test_override_check_refuses_outside_override(self, env):
        env.override.return_value = _override(["opus"], "opus")
        access = ModelAccess.for_user("u1", _app(["sonnet-dep"], "sonnet-dep"))
        access.check("opus")
        with pytest.raises(ModelNotWhitelistedException):
            access.check("sonnet")

    def test_project_check_as_today(self, env):
        access = ModelAccess.for_user("u1", _app(["sonnet-dep"], "sonnet-dep"))
        access.check("sonnet")
        with pytest.raises(ModelNotWhitelistedException):
            access.check("opus")
