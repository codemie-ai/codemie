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

"""ModelAccess: platform -> cohort -> project (or personal override), one swap chain."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from codemie.configs.llm_config import LiteLLMRouterConfig, LLMModel, ModelStatus, RouterTier, RouterTiers
from codemie.core.exceptions import ModelNotWhitelistedException, NoCommonModelException
from codemie.service.llm.model_access import ModelAccess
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
    ):
        self.cohort = cohort
        self.defaults = defaults
        self.override = override
        self.metric = metric
        self.platform_default = platform_default


@pytest.fixture
def env() -> Iterator[Env]:
    with (
        patch(f"{MODULE}.customer_config") as cfg,
        patch(f"{MAS}.customer_config") as mas_cfg,
        patch(f"{MODULE}.cohort_list", return_value=None) as cohort,
        patch(f"{MODULE}.cohort_defaults", return_value=()) as defaults,
        patch(f"{MODULE}.load_user_override", return_value=None) as override,
        patch(f"{MAS}.load_user_override", new=override),
        patch(f"{MODULE}.BaseMonitoringService.send_count_metric") as metric,
        patch.object(llm_service, "get_all_llm_model_info", return_value=CATALOG),
        patch.object(llm_service, "get_llm_routers", return_value=ROUTERS),
        patch.object(LLMService, "default_llm_model", new_callable=PropertyMock, return_value="gpt") as default,
    ):
        cfg.is_feature_enabled.return_value = True
        mas_cfg.is_feature_enabled.return_value = True
        yield Env(cohort, defaults, override, metric, default)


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
    def test_order_platform_then_cohort_then_project(self, env):
        env.cohort.return_value = frozenset({"old", "sonnet", "gpt"})
        access = ModelAccess.for_user("u1", _app(["old-dep", "sonnet-dep", "opus-dep"], "sonnet-dep"))

        assert access.allows("old") is False  # platform-disabled, though cohort and project list it
        assert access.allows("opus") is False  # project lists it, the cohort does not
        assert access.allows("gpt") is False  # the cohort lists it, the project does not
        assert access.allows("sonnet") is True
        assert access.allows(None) is False

    def test_cohort_intersects_the_override_not_the_project(self, env):
        env.cohort.return_value = frozenset({"sonnet", "haiku"})
        env.override.return_value = _override(["opus", "sonnet"], "opus")
        access = ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep"))

        assert access.allows("sonnet") is True
        assert access.allows("haiku") is False  # the override replaces the project list
        assert access.allows("opus") is False  # the cohort does not list it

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
        assert [m.base_name for m in access.filter(CATALOG)] == ["haiku"]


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

    def test_override_default_outside_cohort_skips_to_project_default(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.override.return_value = _override(["opus", "haiku", "sonnet"], "opus")
        access = ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep"))
        assert access.choose(["gpt"], context="t") == "haiku"

    def test_then_platform_default(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.override.return_value = _override(["opus", "haiku", "sonnet"], "opus")
        env.platform_default.return_value = "sonnet"
        access = ModelAccess.for_user("u1", _app(["gpt-dep"], "gpt-dep"))
        assert access.choose(["gpt"], context="t") == "sonnet"

    def test_then_first_allowed_in_catalog_order(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.override.return_value = _override(["opus", "sonnet", "haiku"], "opus")
        access = ModelAccess.for_user("u1", _app(["gpt-dep"], "gpt-dep"))
        assert access.choose(["gpt"], context="t") == "haiku"

    def test_override_default_inside_cohort_is_taken(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.override.return_value = _override(["haiku", "sonnet"], "sonnet-dep")
        access = ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep"))
        assert access.choose(["gpt"], context="t") == "sonnet"

    def test_empty_intersection_names_the_project_not_the_model_lists(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        access = ModelAccess.for_user("u1", _app(["opus-dep", "gpt-dep"], "opus-dep"))

        with pytest.raises(NoCommonModelException) as exc:
            access.choose(["opus"], context="t")
        assert (exc.value.message, exc.value.details) == (
            "Your cohort's models and the models of project 'proj' have no model in common",
            "Ask an administrator to align them.",
        )

    def test_empty_intersection_with_override_names_the_override(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        env.override.return_value = _override(["opus"], "opus")
        with pytest.raises(NoCommonModelException) as exc:
            ModelAccess.for_user("u1", _app(None, None)).choose(["opus"], context="t")
        assert "override" in f"{exc.value.message} {exc.value.details}"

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
        env.override.return_value = _override(["gpt", "haiku", "sonnet", "opus"], "gpt")
        access = ModelAccess.for_user("u1", _app(None, "gpt-dep"))

        assert access.choose(["gpt"], context="t") == "opus"

    def test_platform_default_comes_before_the_cohort_default(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("opus-dep",)
        env.platform_default.return_value = "sonnet"

        assert ModelAccess.for_user("u1", None).choose(["gpt"], context="t") == "sonnet"

    def test_project_default_comes_before_the_cohort_default(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("opus-dep",)

        assert ModelAccess.for_user("u1", _app(None, "sonnet-dep")).choose([], context="t") == "sonnet"

    def test_several_cohorts_take_the_first_default_that_passes_every_step(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet", "opus"})
        env.defaults.return_value = ("gpt-dep", "opus-dep", "sonnet-dep")
        access = ModelAccess.for_user("u1", _app(["haiku-dep", "sonnet-dep"], None))

        assert access.choose(["gpt"], context="t") == "sonnet"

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

    def test_refused_router_names_its_models_when_nothing_is_allowed(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        with pytest.raises(NoCommonModelException) as exc:
            ModelAccess.for_user("u1", _app(["opus-dep"], "opus-dep")).choose(["sy-judged"], context="t")
        assert exc.value.details == (
            "Router 'sy-judged' is not selected in your cohort, and it uses sonnet and gpt (classifier), which your "
            "cohort does not allow. Ask an administrator to align them."
        )

    def test_cohort_with_only_a_refused_router_names_that_router(self, env):
        env.cohort.return_value = frozenset({"sy-judged"})
        with pytest.raises(NoCommonModelException) as exc:
            ModelAccess.for_user("u1", _app(None, None)).choose(["opus"], context="t")
        assert exc.value.details == (
            "Router 'sy-judged' uses sonnet, haiku and gpt (classifier), which your cohort does not allow. "
            "Ask an administrator to update your cohort's models."
        )

    def test_cohort_router_the_project_does_not_allow_is_not_blamed(self, env):
        env.cohort.return_value = frozenset({"sy-judged", "opus"})
        with pytest.raises(NoCommonModelException) as exc:
            ModelAccess.for_user("u1", _app(["haiku-dep"], "haiku-dep")).choose(["opus"], context="t")
        assert exc.value.details == "Ask an administrator to align them."

    def test_cohort_router_the_caller_check_rejects_is_not_blamed(self, env):
        env.cohort.return_value = frozenset({"sy-judged"})
        access = ModelAccess.for_user("u1", _app(None, None))
        with pytest.raises(NoCommonModelException) as exc:
            access.choose(["opus"], context="t", require=lambda name: name != "sy-judged")
        assert exc.value.details == "Ask an administrator to update your cohort's models."

    @pytest.mark.parametrize(
        ("cohort", "allowed", "model", "message"),
        [
            pytest.param({"haiku", "old"}, None, "old", "Model 'old' is not allowed for project 'proj'", id="platform"),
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
        with pytest.raises(NoCommonModelException) as exc:
            ModelAccess.for_user("u1", None).choose(["opus"], context="t")
        assert (exc.value.message, exc.value.details) == (
            "Your cohorts' model lists have no model in common",
            "Ask an administrator to align the cohorts' model lists.",
        )

    def test_nothing_allowed_raises_no_common(self, env):
        env.cohort.return_value = frozenset({"haiku"})
        with pytest.raises(NoCommonModelException):
            ModelAccess.for_user("u1", _app(["opus-dep"], "opus-dep")).check("opus")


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
    def test_names_the_step_that_refused_the_configured_model(self, env, cohort, allowed, configured, reason):
        env.cohort.return_value = frozenset(cohort)
        access = ModelAccess.for_user("u1", _app(allowed, None))
        assert access.substitution_reason(configured, "haiku") == reason

    def test_names_the_cohort_default_when_it_replaces_the_model(self, env):
        env.cohort.return_value = frozenset({"haiku", "sonnet"})
        env.defaults.return_value = ("sonnet",)
        access = ModelAccess.for_user("u1", _app(None, None))
        assert access.substitution_reason("opus", "sonnet") == (
            "The configured model is not allowed by your cohort. Your cohort's default model is used."
        )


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
