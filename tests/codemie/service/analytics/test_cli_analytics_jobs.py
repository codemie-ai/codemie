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

"""Scheduling of the CLI Analytics storage's background jobs."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from datetime import UTC, datetime, timedelta

from apscheduler.triggers.interval import IntervalTrigger

from codemie.configs.customer_config import CustomerConfig
from codemie.configs.llm_config import CostConfig, LiteLLMModels, LLMModel
from codemie.repository.cli_analytics.factory import CliAnalyticsStorage
from codemie.service.customer_config_declarations import by_component_id
from codemie.repository.cli_analytics.ports import CliAnalyticsStorageConfigError, ModelRates, ScheduledJob
from codemie.service.analytics import cli_analytics_jobs
from codemie.service.analytics.cli_analytics_jobs import (
    SideModelRates,
    CliAnalyticsJobsScheduler,
    start_cli_analytics_runtime,
    stop_cli_analytics_runtime,
)
from codemie.service.analytics.delivery_framework import classify_delivery_framework


def _runtime(*jobs: ScheduledJob) -> MagicMock:
    runtime = MagicMock()
    runtime.jobs.return_value = list(jobs)
    runtime.start = AsyncMock()
    runtime.aclose = AsyncMock()
    return runtime


def test_each_job_runs_at_its_interval_one_at_a_time_and_late_rather_than_skipped():
    scheduler = MagicMock(running=False)
    refresh = ScheduledJob("refresh", 30, AsyncMock())
    maintenance = ScheduledJob("maintenance", 3600, AsyncMock())

    CliAnalyticsJobsScheduler(scheduler, _runtime(refresh, maintenance)).start()

    calls = {c.kwargs["id"]: c.kwargs for c in scheduler.add_job.call_args_list}
    assert set(calls) == {"refresh", "maintenance"}
    for job_id, seconds in (("refresh", 30), ("maintenance", 3600)):
        trigger = calls[job_id]["trigger"]
        assert isinstance(trigger, IntervalTrigger)
        assert trigger.interval.total_seconds() == seconds
        assert calls[job_id]["max_instances"] == 1
        assert calls[job_id]["coalesce"] is True
        assert calls[job_id]["replace_existing"] is True
        # APScheduler drops a run whose start is more than 1 s late by default.
        assert calls[job_id].get("misfire_grace_time", "default") is None
    scheduler.start.assert_called_once()


def test_a_job_that_names_its_first_run_starts_then_and_the_others_one_interval_after_the_start():
    scheduler = MagicMock(running=False)
    soon = ScheduledJob("soon", 14400, AsyncMock(), first_run_s=600)
    later = ScheduledJob("later", 3600, AsyncMock())
    before = datetime.now(UTC)

    CliAnalyticsJobsScheduler(scheduler, _runtime(soon, later)).start()

    calls = {c.kwargs["id"]: c.kwargs for c in scheduler.add_job.call_args_list}
    first = calls["soon"]["next_run_time"]
    assert before + timedelta(seconds=600) <= first <= datetime.now(UTC) + timedelta(seconds=600)
    assert calls["soon"]["trigger"].interval.total_seconds() == 14400  # then every interval
    # `next_run_time=None` would pause the job: a job without a first run does not pass the argument at all.
    assert "next_run_time" not in calls["later"]


@pytest.mark.asyncio
async def test_a_failing_job_is_logged_and_the_scheduler_keeps_running():
    scheduler = MagicMock(running=True)
    failing = ScheduledJob("refresh", 30, AsyncMock(side_effect=RuntimeError("database gone")))
    CliAnalyticsJobsScheduler(scheduler, _runtime(failing)).start()
    wrapped = scheduler.add_job.call_args.args[0]

    with patch.object(cli_analytics_jobs, "logger") as logger:
        await wrapped()  # must not raise into APScheduler

    assert "refresh" in logger.exception.call_args.args[0]


def test_stop_shuts_the_scheduler_down_without_waiting():
    scheduler = MagicMock(running=True)

    CliAnalyticsJobsScheduler(scheduler, _runtime()).stop()

    scheduler.shutdown.assert_called_once_with(wait=False)


def _feature(enabled: bool):
    return patch.object(CustomerConfig, "is_feature_enabled", return_value=enabled)


@pytest.mark.asyncio
async def test_nothing_is_built_or_started_while_the_cli_analytics_feature_is_disabled():
    get_storage = MagicMock()

    with _feature(False) as is_enabled, patch.object(cli_analytics_jobs, "get_cli_analytics_storage", get_storage):
        assert await start_cli_analytics_runtime() is None

    is_enabled.assert_called_once_with("cliAnalytics")
    get_storage.assert_not_called()  # no connection pool, no migration, no job


def test_the_feature_flag_is_read_at_boot_because_it_cannot_change_at_runtime():
    # start_cli_analytics_runtime checks the cliAnalytics on/off flag once, at boot. The component may
    # declare other settings (classification, personal ingest), but if it ever declares the on/off flag
    # as a dynamic field, the runtime must also be started when an admin switches the feature on.
    declaration = by_component_id("features:cliAnalytics")
    fields = {f.name.lower() for f in declaration.fields} if declaration else set()
    assert "enabled" not in fields


@pytest.mark.asyncio
async def test_a_storage_that_refuses_its_configuration_does_not_stop_the_application():
    # E.g. a URL asking for a security setting the analytics driver cannot apply: analytics
    # fails closed, and the rest of the application still starts.
    refused = MagicMock(side_effect=CliAnalyticsStorageConfigError("the analytics database URL sets channel_binding"))

    with (
        _feature(True),
        patch.object(cli_analytics_jobs, "get_cli_analytics_storage", refused),
        patch.object(cli_analytics_jobs, "logger") as logger,
    ):
        assert await start_cli_analytics_runtime() is None

    assert "channel_binding" in str(logger.error.call_args)


@pytest.mark.asyncio
async def test_a_storage_without_background_work_starts_nothing() -> None:
    storage = CliAnalyticsStorage(reader=MagicMock(), ingestor=MagicMock())

    with _feature(True), patch.object(cli_analytics_jobs, "get_cli_analytics_storage", return_value=storage):
        assert await start_cli_analytics_runtime() is None


@pytest.mark.asyncio
async def test_a_storage_with_a_runtime_is_started_and_scheduled() -> None:
    runtime = _runtime(ScheduledJob("refresh", 30, AsyncMock()))
    storage = CliAnalyticsStorage(reader=MagicMock(), ingestor=MagicMock(), runtime=runtime)

    with (
        _feature(True),
        patch.object(cli_analytics_jobs, "get_cli_analytics_storage", return_value=storage),
        patch.object(cli_analytics_jobs, "AsyncIOScheduler") as scheduler_type,
    ):
        order = MagicMock()  # one parent to read the order of the calls off
        order.attach_mock(runtime.set_classifier, "set_classifier")
        order.attach_mock(runtime.set_rates, "set_rates")
        order.attach_mock(runtime.start, "runtime_start")
        order.attach_mock(scheduler_type.return_value.add_job, "add_job")
        jobs = await start_cli_analytics_runtime()
        await asyncio.sleep(0)  # the storage prepares itself in the background

    runtime.start.assert_awaited_once()
    assert jobs is not None
    # The runtime's own job and the warm-up of the user rollup's answer.
    added = scheduler_type.return_value.add_job.call_args_list
    assert [c.kwargs["id"] for c in added] == ["refresh", "cli_analytics_user_rollup_warm"]
    # The refresher gets the delivery-framework classifier before anything can run it.
    runtime.set_classifier.assert_called_once_with(classify_delivery_framework)
    # The repository never imports the service: the parity job's reporter is handed in here.
    runtime.set_parity_reporter.assert_called_once_with(cli_analytics_jobs.report_user_rollup_parity)
    # The rates version reaches the runtime and the reader as one shared callable.
    (version_source,) = runtime.set_rates.call_args.args
    storage.reader.set_rates.assert_called_once_with(version_source)
    # The stored keys are priced with the request-time resolution of each raw model name.
    # ... with the rates a LiteLLM fetch found for a name the pod's catalog lacks (EPMCDME-18941): one object answers
    # both, and the catalog itself is never reloaded by it.
    rates, catch_up = runtime.set_rates.call_args.kwargs["rates"], runtime.set_rates.call_args.kwargs["catch_up"]
    assert isinstance(rates.__self__, SideModelRates) and rates.__func__ is SideModelRates.rates
    assert catch_up.__self__ is rates.__self__ and catch_up.__func__ is SideModelRates.catch_up
    assert [c[0] for c in order.mock_calls] == ["set_classifier", "set_rates", "add_job", "add_job", "runtime_start"]


@pytest.mark.asyncio
async def test_the_parity_reporter_sends_one_count_metric_named_by_the_label():
    with patch.object(cli_analytics_jobs.BaseMonitoringService, "send_count_metric") as send:
        cli_analytics_jobs.report_user_rollup_parity("rollup_mismatch", ("sessions", "cost"))

    send.assert_called_once()
    assert send.call_args.kwargs["name"] == "cli_analytics_user_rollup_parity"
    assert send.call_args.kwargs["attributes"] == {"label": "rollup_mismatch", "keys": "sessions,cost"}


@pytest.mark.asyncio
async def test_the_application_does_not_wait_for_the_analytics_database_at_startup():
    # A black-holed database or a migration lock held by a stuck pod must not delay startup.
    never = asyncio.Event()
    runtime = _runtime(ScheduledJob("refresh", 30, AsyncMock()))
    runtime.start = AsyncMock(side_effect=never.wait)
    storage = CliAnalyticsStorage(reader=MagicMock(), ingestor=MagicMock(), runtime=runtime)

    with (
        _feature(True),
        patch.object(cli_analytics_jobs, "get_cli_analytics_storage", return_value=storage),
        patch.object(cli_analytics_jobs, "AsyncIOScheduler") as scheduler_type,
    ):
        jobs = await asyncio.wait_for(start_cli_analytics_runtime(), timeout=1)
        assert scheduler_type.return_value.add_job.call_count == 2  # the runtime's job and the rollup warm-up

        await stop_cli_analytics_runtime(jobs)  # a start still pending is cancelled

    runtime.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_stopping_never_fails_the_application_shutdown():
    runtime = _runtime()
    runtime.aclose.side_effect = OSError("connection reset")
    jobs = CliAnalyticsJobsScheduler(MagicMock(running=True), runtime)

    with patch.object(cli_analytics_jobs, "logger") as logger:
        await stop_cli_analytics_runtime(jobs)

    logger.exception.assert_called_once()


@pytest.mark.asyncio
async def test_stopping_closes_the_runtime_after_the_scheduler():
    runtime = _runtime()
    jobs = CliAnalyticsJobsScheduler(MagicMock(running=True), runtime)

    await stop_cli_analytics_runtime(jobs)

    jobs._scheduler.shutdown.assert_called_once_with(wait=False)
    runtime.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_stopping_without_a_runtime_does_nothing():
    await stop_cli_analytics_runtime(None)


# ── the warm-up of the user rollup's answer ──


class _WarmReader:
    def __init__(self, served, overview=None, overview_fails_on=None):
        self.served, self.overview, self.overview_fails_on = served, overview, overview_fails_on
        self.windows, self.overview_windows = [], []

    async def rollup_users(self, f, rate_of, max_age_s):
        self.windows.append((f.start_dt, f.scope))
        return self.served

    async def rollup_overview(self, f, rate_of, max_age_s, users=False):
        self.overview_windows.append(f.start_dt)
        if self.overview_fails_on == len(self.overview_windows):
            raise RuntimeError("the window's overview read failed")
        return self.overview


def _admin_request_filter(period):
    from codemie.repository.cli_analytics.filters import LocalAnalyticsFilter
    from codemie.repository.cli_analytics.scope import ViewerScope
    from codemie.service.analytics.time_parser import TimeParser

    start, end = TimeParser.parse(period, None, None)
    scope = ViewerScope(viewer_email="admin@example.com", unrestricted=True, admin_projects=frozenset(), mode="exclude")
    return LocalAnalyticsFilter(start_dt=start, end_dt=end, scope=scope)


@pytest.mark.asyncio
async def test_the_warm_up_does_nothing_while_nobody_uses_the_rollup():
    from codemie.service.analytics import dashboard_cache as dc
    from codemie.service.analytics.cli_analytics_jobs import warm_user_rollup

    dc.reset_dashboard_cache()
    reader = _WarmReader(object())

    await warm_user_rollup(reader)

    assert reader.windows == []


@pytest.mark.asyncio
async def test_the_warmed_answer_is_found_by_the_key_of_a_real_admin_request():
    from codemie.service.analytics import dashboard_cache as dc
    from codemie.service.analytics.cli_analytics_jobs import WARM_PERIODS, warm_user_rollup

    dc.reset_dashboard_cache()
    dc.mark_rollup_used()
    served = object()
    reader = _WarmReader(served)

    await warm_user_rollup(reader)

    assert len(reader.windows) == len(WARM_PERIODS)
    for period in WARM_PERIODS:
        assert dc.get_ranking_cache().get(dc.rollup_key(_admin_request_filter(period))) is served


@pytest.mark.asyncio
async def test_the_overview_answer_is_warmed_under_the_key_its_request_reads():
    from codemie.service.analytics import dashboard_cache as dc
    from codemie.service.analytics.cli_analytics_jobs import WARM_PERIODS, warm_user_rollup

    dc.reset_dashboard_cache()
    dc.mark_rollup_used()
    overview = object()

    await warm_user_rollup(_WarmReader(None, overview))

    for period in WARM_PERIODS:
        key = dc.rollup_key(_admin_request_filter(period), "overview-rollup")
        assert dc.get_ranking_cache().get(key) is overview


@pytest.mark.asyncio
async def test_nothing_is_warmed_when_the_rollup_cannot_answer():
    from codemie.service.analytics import dashboard_cache as dc
    from codemie.service.analytics.cli_analytics_jobs import warm_user_rollup

    dc.reset_dashboard_cache()
    dc.mark_rollup_used()

    await warm_user_rollup(_WarmReader(None))

    assert dc.get_ranking_cache().get(dc.rollup_key(_admin_request_filter("last_30_days"))) is None


@pytest.mark.asyncio
async def test_an_overview_read_that_fails_does_not_skip_the_remaining_windows():
    from codemie.service.analytics import dashboard_cache as dc
    from codemie.service.analytics.cli_analytics_jobs import WARM_PERIODS, warm_user_rollup

    dc.reset_dashboard_cache()
    dc.mark_rollup_used()
    served, overview = object(), object()
    reader = _WarmReader(served, overview, overview_fails_on=1)

    await warm_user_rollup(reader)  # does not raise

    assert len(reader.windows) == len(WARM_PERIODS) == len(reader.overview_windows)  # every window was tried
    first, second = (_admin_request_filter(p) for p in WARM_PERIODS)
    cache = dc.get_ranking_cache()
    assert cache.get(dc.rollup_key(first)) is served  # the Users answer of the failed window is kept
    assert cache.get(dc.rollup_key(first, "overview-rollup")) is None  # the failed read warmed nothing
    assert cache.get(dc.rollup_key(second, "overview-rollup")) is overview  # the next window was warmed
    assert cache.get(dc.rollup_key(second, "overview-rollup", True)) is overview  # and for a request that counts users


def test_the_request_catalog_needs_no_load_without_litellm():
    with (
        patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=False),
        patch("codemie.rest_api.litellm_models_recovery.initialize_litellm_models") as load,
    ):
        assert cli_analytics_jobs.load_request_catalog() is True
    load.assert_not_called()


@pytest.fixture
def litellm_on():
    """LiteLLM is on, for the catalog load and for the service lookup of the model fetch."""
    with (
        patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True),
        patch("codemie.enterprise.litellm.dependencies.is_litellm_enabled", return_value=True),
    ):
        yield


@pytest.fixture
def no_litellm_service():
    """A process the API lifespan never ran in: no global LiteLLM service, and none left behind."""
    from codemie.enterprise.litellm import get_global_litellm_service, set_global_litellm_service

    before = get_global_litellm_service()
    set_global_litellm_service(None)
    yield
    set_global_litellm_service(before)


def test_a_standalone_process_creates_the_litellm_service_and_loads_the_models(litellm_on, no_litellm_service):
    # The real load path, not a patched `initialize_litellm_models`: without the service the API creates at startup,
    # `get_available_models` raises "LiteLLM service is not available" and the load fails even with the proxy up
    from codemie.configs.llm_config import LiteLLMModels, LLMModel
    from codemie.enterprise.litellm import get_global_litellm_service

    service = MagicMock()
    service.get_available_models.return_value = [{"model_name": "m0"}]
    models = LiteLLMModels(chat_models=[LLMModel(base_name="m0", deployment_name="m0", enabled=True)])
    with (
        patch("codemie.enterprise.litellm.initialize_litellm_from_config", return_value=service) as create,
        patch("codemie.enterprise.litellm.dependencies._map_raw_models", return_value=models),
        patch("codemie.service.llm_proxy.provider_registry.get_active_llm_proxy_provider"),
        patch("codemie.service.llm_service.llm_service.llm_service") as llm,
    ):
        assert cli_analytics_jobs.load_request_catalog() is True
        assert get_global_litellm_service() is service

    create.assert_called_once_with()
    service.get_available_models.assert_called_once()
    llm.initialize_default_litellm_models.assert_called_once_with(models)


def test_the_request_catalog_is_not_loaded_when_the_litellm_service_cannot_be_created(litellm_on, no_litellm_service):
    with (
        patch("codemie.enterprise.litellm.initialize_litellm_from_config", return_value=None),
        patch("codemie.rest_api.litellm_models_recovery.initialize_litellm_models") as load,
    ):
        assert cli_analytics_jobs.load_request_catalog() is False
    load.assert_not_called()


@pytest.mark.parametrize("loaded", [True, False])
def test_the_request_catalog_loads_the_litellm_models_and_says_whether_they_loaded(loaded):
    # A standalone command prices from YAML until the LiteLLM models are loaded, as the API loads them at startup
    # A service the API (or an earlier call) created is reused, not created again
    with (
        patch("codemie.enterprise.litellm.is_litellm_enabled", return_value=True),
        patch("codemie.enterprise.litellm.get_global_litellm_service", return_value=MagicMock()),
        patch("codemie.enterprise.litellm.initialize_litellm_from_config") as create,
        patch("codemie.rest_api.litellm_models_recovery.initialize_litellm_models", return_value=loaded) as load,
    ):
        assert cli_analytics_jobs.load_request_catalog() is loaded
    load.assert_called_once_with()
    create.assert_not_called()


def _model(name: str, rate: float = 1e-06) -> LLMModel:
    return LLMModel(base_name=name, deployment_name=name, enabled=True, cost=CostConfig(input=rate, output=rate))


class _LiteLLM:
    """The pod's catalog (`known`), what LiteLLM lists now (`upstream`), and a clock the test moves."""

    def __init__(self, known: set[str], upstream: set[str] | None = None) -> None:
        self.known = set(known)
        self.upstream = set(upstream if upstream is not None else known)
        self.fetches = 0
        self.now = 0.0

    def catalog_rates(self, names):
        return {n: ModelRates(n, input=2e-06) if n in self.known else ModelRates(n) for n in names}

    async def fetch(self):
        self.fetches += 1
        return LiteLLMModels(chat_models=[_model(name) for name in sorted(self.upstream)])

    def side(self) -> SideModelRates:
        return SideModelRates(fetch=self.fetch, catalog_rates=self.catalog_rates, clock=lambda: self.now)


@pytest.mark.asyncio
async def test_a_name_the_catalog_lacks_is_priced_from_the_fetch_without_touching_the_catalog():
    litellm = _LiteLLM({"sonnet"}, upstream={"new-model"})  # sonnet is retired upstream, still in the pod's catalog
    side = litellm.side()

    assert side.rates(["new-model"])["new-model"] == ModelRates("new-model")
    assert await side.catch_up(["sonnet", "new-model"]) == ["new-model"]
    assert litellm.fetches == 1

    rates = side.rates(["sonnet", "new-model", "other"])
    assert rates["new-model"] == ModelRates("new-model", 1e-06, 1e-06)
    assert rates["sonnet"] == ModelRates("sonnet", input=2e-06)  # the catalog's rate wins and stays
    assert rates["other"] == ModelRates("other")
    assert litellm.known == {"sonnet"}  # nothing was applied to the catalog
    assert await side.catch_up(["new-model"]) == []  # priced now: no fetch
    assert litellm.fetches == 1


@pytest.mark.asyncio
async def test_known_models_and_empty_names_never_fetch():
    litellm = _LiteLLM({"sonnet"})
    side = litellm.side()

    assert await side.catch_up(["sonnet", ""]) == []
    assert await side.catch_up([]) == []
    assert litellm.fetches == 0


@pytest.mark.asyncio
async def test_fetches_are_at_least_the_interval_apart():
    litellm = _LiteLLM(set(), upstream=set())  # LiteLLM does not know them either, for now
    side = litellm.side()

    await side.catch_up(["a"])
    litellm.now = SideModelRates.INTERVAL_S - 1
    litellm.upstream = {"b"}
    assert await side.catch_up(["b"]) == []  # too soon after the last fetch
    litellm.now = SideModelRates.INTERVAL_S
    assert await side.catch_up(["b"]) == ["b"]
    assert litellm.fetches == 2


@pytest.mark.asyncio
async def test_a_name_the_fetch_did_not_price_is_not_fetched_for_until_it_is_forgotten():
    litellm = _LiteLLM(set(), upstream={"other"})  # a model nobody prices: a typo, a test model without a price
    side = litellm.side()

    await side.catch_up(["typo"])
    litellm.now = SideModelRates.FORGET_S - 1
    assert await side.catch_up(["typo"]) == []
    assert litellm.fetches == 1
    litellm.now = SideModelRates.FORGET_S
    litellm.upstream = {"other", "typo"}  # added to LiteLLM meanwhile
    assert await side.catch_up(["typo"]) == ["typo"]
    assert litellm.fetches == 2


@pytest.mark.asyncio
async def test_a_fetched_rate_is_kept_for_a_while_then_fetched_again():
    litellm = _LiteLLM(set(), upstream={"new-model"})
    side = litellm.side()

    await side.catch_up(["new-model"])
    litellm.now = SideModelRates.KEEP_S - 1
    assert side.rates(["new-model"])["new-model"].input == 1e-06
    litellm.now = SideModelRates.KEEP_S
    assert side.rates(["new-model"])["new-model"] == ModelRates("new-model")
    litellm.upstream = set()  # retired upstream meanwhile: no longer priced for new rows
    assert await side.catch_up(["new-model"]) == []
    assert litellm.fetches == 2


@pytest.mark.asyncio
async def test_a_failing_or_hanging_fetch_is_swallowed_and_retried_after_the_interval():
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("LiteLLM down")
        await asyncio.sleep(3600)  # hangs

    now = 0.0
    side = SideModelRates(fetch=fetch, catalog_rates=lambda names: {n: ModelRates(n) for n in names}, clock=lambda: now)

    assert await side.catch_up(["new-model"]) == []
    now = SideModelRates.INTERVAL_S
    with patch.object(SideModelRates, "FETCH_TIMEOUT_S", 0.01):
        assert await side.catch_up(["new-model"]) == []
    assert calls == 2  # a failed fetch proves nothing about the name: it is not remembered as missing
    now = 2 * SideModelRates.INTERVAL_S
    with patch.object(SideModelRates, "FETCH_TIMEOUT_S", 0.01):
        await side.catch_up(["new-model"])
    assert calls == 3


@pytest.mark.asyncio
async def test_a_fetched_route_takes_its_own_price_before_the_plain_name() -> None:
    eu, us, unlisted = (f"bedrock/converse/{r}.anthropic.claude-new-9" for r in ("eu", "us", "ap"))
    fetched = LiteLLMModels(
        chat_models=[_model("claude-new-9", 3e-06)],
        route_costs={eu: CostConfig(input=3.3e-06, output=1e-05), us: CostConfig(input=3e-06, output=1e-05)},
    )
    side = SideModelRates(
        fetch=AsyncMock(return_value=fetched), catalog_rates=lambda names: {n: ModelRates(n) for n in names}
    )

    await side.catch_up([eu, us, unlisted, "claude-new-9"])

    rates = side.rates([eu, us, unlisted, "claude-new-9"])
    assert [rates[n].input for n in (eu, us, unlisted, "claude-new-9")] == [3.3e-06, 3e-06, 3e-06, 3e-06]


@pytest.mark.asyncio
async def test_only_a_fetched_rate_is_marked_as_fetched() -> None:
    litellm = _LiteLLM({"sonnet"}, upstream={"new-model"})
    side = litellm.side()
    await side.catch_up(["new-model"])

    rates = side.rates(["sonnet", "new-model"])
    assert rates["new-model"].fetched and not rates["sonnet"].fetched
