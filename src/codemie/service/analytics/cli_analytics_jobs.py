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

"""Background jobs of the CLI Analytics storage.

The storage adapter decides which jobs it needs (rollup refresh and partition
maintenance) and takes care of running each on one pod only. This
module schedules them with APScheduler and ties them to the application lifecycle.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from codemie.configs.config import config
from codemie.configs.customer_config import customer_config
from codemie.configs.llm_config import LiteLLMModels
from codemie.repository.cli_analytics.factory import get_cli_analytics_storage
from codemie.repository.cli_analytics.filters import LocalAnalyticsFilter
from codemie.repository.cli_analytics.ports import (
    CliAnalyticsRuntime,
    CliAnalyticsStorageConfigError,
    ModelRates,
    RatesFor,
    ScheduledJob,
)
from codemie.repository.cli_analytics.postgres.engine import job_scope
from codemie.repository.cli_analytics.postgres.rates_version import RatesVersionProvider, rates_version
from codemie.repository.cli_analytics.postgres.user_rollup import ROLLUP_SCOPE
from codemie.service.analytics.dashboard_cache import (
    get_ranking_cache,
    rollup_key,
    rollup_max_age_s,
    rollup_recently_used,
)
from codemie.service.analytics.time_parser import TimeParser
from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService
from codemie.service.analytics.handlers.coding_agent_pricing import catalog_rate_fingerprint, model_rates_for
from codemie.service.analytics.delivery_framework import classify_delivery_framework

logger = logging.getLogger(__name__)


def _guarded(job: ScheduledJob) -> Callable[[], Awaitable[None]]:
    async def run() -> None:
        try:
            await job.run()
        except Exception:
            logger.exception(f"cli_analytics: background job {job.job_id} failed")

    return run


WARM_PERIODS = ("last_7_days", "last_30_days")


async def warm_user_rollup(reader: Any) -> None:
    """Keep the user rollup's answer for the usual windows in the in-memory cache, so a first load of the Users tab only
    formats it. Only while the rollup is in use (a request asked for it lately): an idle system does no extra work."""
    cache = get_ranking_cache()
    if not (cache.enabled and config.CLI_ANALYTICS_USER_ROLLUP_ENABLED and rollup_recently_used()):
        return
    with job_scope():  # its reads take the jobs' connections, not a dashboard request's
        await _warm_periods(reader, cache)


async def _warm_periods(reader: Any, cache: Any) -> None:
    ttl_s = 3.0 * config.CLI_ANALYTICS_USER_ROLLUP_WARM_S
    for period in WARM_PERIODS:
        start, end = TimeParser.parse(period, None, None)
        f = LocalAnalyticsFilter(scope=ROLLUP_SCOPE, start_dt=start, end_dt=end)
        served = await reader.rollup_users(f, model_rates_for, rollup_max_age_s())
        if served is not None:
            cache.put(rollup_key(f), served, ttl_s=ttl_s)
        # The Overview is the tab the CLI analytics page opens on: its rollup answer is kept warm as well. A failure
        # here (a timeout, a broken connection) is logged and does not skip the remaining windows.
        try:
            overview = await reader.rollup_overview(f, model_rates_for, rollup_max_age_s(), True)
        except Exception as exc:  # noqa: BLE001 - the warm-up is best effort
            logger.warning(f"cli_analytics: overview rollup not warmed for {period}: {exc!r}")
            continue
        if overview is not None:
            # The answer counts the developers, so it serves a request that asks for them and one that does not.
            cache.put(rollup_key(f, "overview-rollup"), overview, ttl_s=ttl_s)
            cache.put(rollup_key(f, "overview-rollup", True), overview, ttl_s=ttl_s)


class CliAnalyticsJobsScheduler:
    def __init__(
        self, scheduler: AsyncIOScheduler, runtime: CliAnalyticsRuntime, extra_jobs: list[ScheduledJob] | None = None
    ) -> None:
        self._scheduler = scheduler
        self._runtime = runtime
        self._extra_jobs = extra_jobs or []
        self.startup: asyncio.Task | None = None  # the storage preparing itself (migrations, partitions)

    @property
    def runtime(self) -> CliAnalyticsRuntime:
        return self._runtime

    def start(self) -> None:
        for job in [*self._runtime.jobs(), *self._extra_jobs]:
            # A job that must not wait a whole interval after a start names its first run; `next_run_time=None` would
            # pause the job, so it is passed only when set.
            first_run = (
                {}
                if job.first_run_s is None
                else {"next_run_time": datetime.now(UTC) + timedelta(seconds=job.first_run_s)}
            )
            self._scheduler.add_job(
                _guarded(job),
                trigger=IntervalTrigger(seconds=job.interval_seconds),
                id=job.job_id,
                name=job.job_id,
                replace_existing=True,
                max_instances=1,  # a run still going when the next is due skips the next
                coalesce=True,
                # Run late rather than never: by default APScheduler drops a run that starts
                # more than 1 s late, e.g. when the event loop was busy at that moment.
                misfire_grace_time=None,
                **first_run,
            )
            logger.info(f"cli_analytics: scheduled {job.job_id} every {job.interval_seconds}s")
        if not self._scheduler.running:
            self._scheduler.start()

    def stop(self) -> None:
        self._scheduler.shutdown(wait=False)


def model_rates_by_name(names: Iterable[str]) -> dict[str, ModelRates]:
    """The `RatesFor` of the stored session sort keys: each raw model name resolved with `model_rates_for`, exactly as
    a request resolves the raw names of its window, so aliases and normalised names are priced alike."""
    return {name: model_rates_for(name) for name in dict.fromkeys(names)}


async def _fetch_catalog() -> LiteLLMModels | None:
    from codemie.rest_api.litellm_models_recovery import fetch_litellm_catalog

    return await fetch_litellm_catalog()


def _priced(rates: ModelRates) -> bool:
    return rates != ModelRates(rates.model)


class SideModelRates:
    """Rates for the raw model names this pod's catalog does not price (EPMCDME-18941), kept beside the catalog.

    The catalog is the pod's own copy, loaded at startup and otherwise only by the admin reload of the pod that
    serves it, so a model added to LiteLLM since is unknown to it: the refresher would freeze its session as `unpriced`,
    and its cost would follow the live catalog (0 once the model is gone). `catch_up` (the refresher's `CatchUpCatalog`,
    asked by its repair of `unpriced` rows outside any transaction) fetches the LiteLLM model list for such names and
    keeps the rates of the names it prices (a route at its own price first); `rates` (the runtime's `RatesFor`) is
    the catalog with those rates filled in for the names the catalog does not price. The catalog itself, its rates
    version and every name it prices are never touched, so the pods keep agreeing on the version and a model retired
    from LiteLLM but still in the catalog keeps its catalog rates.

    Fetches are at least `INTERVAL_S` apart and bounded by `FETCH_TIMEOUT_S`; a name a fetch did not price (a typo,
    a model nobody prices) is not fetched for again for `FORGET_S`; a fetched rate is used for `KEEP_S`, then fetched
    again when a batch still carries the name. Never raises."""

    INTERVAL_S = 60.0
    FORGET_S = 900.0
    KEEP_S = 3600.0
    FETCH_TIMEOUT_S = config.LITELLM_LIST_REQUEST_TIMEOUT + 5.0  # the client's own limit ends the request first
    MAX_NAMES = 1000

    def __init__(
        self,
        fetch: Callable[[], Awaitable[LiteLLMModels | None]] = _fetch_catalog,
        catalog_rates: RatesFor = model_rates_by_name,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch
        self._catalog_rates = catalog_rates
        self._clock = clock
        self._last_fetch: float | None = None
        self._side: dict[str, tuple[ModelRates, float]] = {}  # names the catalog does not price: rates, fetched at
        self._missing: dict[str, float] = {}  # names a fetch did not price, and when

    def rates(self, names: Iterable[str]) -> dict[str, ModelRates]:
        """The `RatesFor` of the refresher and the maintenance: the catalog's, a fetched rate for a name it lacks."""
        resolved = dict(self._catalog_rates(names))
        now = self._clock()
        for name, rates in resolved.items():
            side = None if _priced(rates) else self._side.get(name)
            if side is not None and now - side[1] < self.KEEP_S:
                resolved[name] = side[0]
        return resolved

    async def catch_up(self, names: Sequence[str]) -> list[str]:
        """Fetch rates for the names of `names` neither the catalog nor a kept rate prices; returns those it priced."""
        now = self._clock()
        unknown = [
            name
            for name, rates in self.rates([n for n in dict.fromkeys(names) if n]).items()
            if not _priced(rates) and now - self._missing.get(name, now - self.FORGET_S) >= self.FORGET_S
        ]
        if not unknown or (self._last_fetch is not None and now - self._last_fetch < self.INTERVAL_S):
            return []
        self._last_fetch = now
        try:
            async with asyncio.timeout(self.FETCH_TIMEOUT_S):
                fetched = await self._fetch()
        except Exception as exc:  # noqa: BLE001 - the refresher prices with the catalog as it is
            logger.warning(f"cli_analytics: LiteLLM models not fetched for unknown model names: {exc!r}")
            return []
        if fetched is None:
            return []
        priced = []
        for name in unknown:
            rates = model_rates_for(name, fetched)
            if _priced(rates):
                self._side[name] = (dataclasses.replace(rates, fetched=True), now)
                self._missing.pop(name, None)
                priced.append(name)
            else:
                self._missing[name] = now
        self._side = _newest(self._side, lambda kept: kept[1], self.MAX_NAMES)
        self._missing = _newest(self._missing, lambda at: at, self.MAX_NAMES)
        logger.info(f"cli_analytics: LiteLLM priced {len(priced)} of {len(unknown)} model names the catalog lacks")
        return priced


def _newest(items: dict[str, Any], at: Callable[[Any], float], limit: int) -> dict[str, Any]:
    if len(items) <= limit:
        return items
    return dict(sorted(items.items(), key=lambda item: at(item[1]))[-limit:])


def load_request_catalog() -> bool:
    """Load into this process the catalog a request prices with, for a standalone command (`sort_keys_cli`) that writes
    money a later read keeps. The API loads the LiteLLM models at startup; a process that does not prices from the YAML
    catalog until they are loaded. True when the catalog is the one a request uses: LiteLLM is off, or its models
    loaded. False when LiteLLM is on and its models could not be loaded (the rates would be the YAML ones). The
    LiteLLM service the load fetches through is created at API startup; a standalone process creates it here, the same
    way (`initialize_litellm_from_config`), or the fetch finds no service and fails even with the proxy up."""
    from codemie.enterprise.litellm import (
        get_global_litellm_service,
        initialize_litellm_from_config,
        is_litellm_enabled,
        set_global_litellm_service,
    )

    if not is_litellm_enabled():
        return True
    if get_global_litellm_service() is None:
        service = initialize_litellm_from_config()
        if service is None:
            return False
        set_global_litellm_service(service)
    from codemie.rest_api.litellm_models_recovery import initialize_litellm_models

    return initialize_litellm_models()


def catalog_rates_version() -> str:
    """The version of everything the rate resolution reads (see `catalog_rate_fingerprint`): it changes whenever the
    rates of any raw model name can change, so a stamp equal to it names the rates `model_rates_by_name` answers."""
    return rates_version(catalog_rate_fingerprint())


def report_user_rollup_parity(label: str, keys: tuple[str, ...]) -> None:
    """Count one reported difference between the user rollup and the live statements (see the parity job)."""
    BaseMonitoringService.send_count_metric(
        name="cli_analytics_user_rollup_parity", attributes={"label": label, "keys": ",".join(keys)}
    )


async def start_cli_analytics_runtime() -> CliAnalyticsJobsScheduler | None:
    """Prepare the configured storage and schedule its background jobs, if it has any.

    Nothing is built while the CLI Analytics feature is disabled: its endpoints answer 404,
    so a storage would only hold connections and run jobs for nobody. The flag comes from
    YAML or the environment and cannot change while the process runs.
    """
    if not customer_config.is_feature_enabled("cliAnalytics"):
        return None
    try:
        storage = get_cli_analytics_storage()
        runtime = storage.runtime
    except CliAnalyticsStorageConfigError as exc:
        # The configured storage refuses its configuration (its endpoints fail with it); the
        # application itself still starts.
        logger.error(f"cli_analytics: the configured analytics storage cannot be used: {exc}")
        return None
    if runtime is None:
        return None
    # The repository layer never imports the service layer: the refresher gets the classifier here.
    runtime.set_classifier(classify_delivery_framework)
    # Likewise the rates: one version provider, so the catalog is hashed once while it does not change, and the
    # request-time resolution of each raw model name, so a stored cost key equals today's statement.
    current_rates_version = RatesVersionProvider(catalog_rate_fingerprint).current
    side_rates = SideModelRates()  # a model added to LiteLLM since the catalog was loaded (EPMCDME-18941)
    runtime.set_rates(current_rates_version, rates=side_rates.rates, catch_up=side_rates.catch_up)
    runtime.set_parity_reporter(report_user_rollup_parity)
    storage.reader.set_rates(current_rates_version)
    extra = []
    if config.CLI_ANALYTICS_USER_ROLLUP_ENABLED and config.CLI_ANALYTICS_USER_ROLLUP_WARM_S > 0:
        reader = storage.reader
        extra.append(
            ScheduledJob(
                "cli_analytics_user_rollup_warm",
                config.CLI_ANALYTICS_USER_ROLLUP_WARM_S,
                lambda: warm_user_rollup(reader),
            )
        )
    jobs = CliAnalyticsJobsScheduler(AsyncIOScheduler(), runtime, extra)
    jobs.start()
    # The application does not wait: an unreachable analytics database only delays analytics.
    jobs.startup = asyncio.create_task(runtime.start())
    return jobs


async def stop_cli_analytics_runtime(jobs: CliAnalyticsJobsScheduler | None) -> None:
    """Stop the jobs and close the storage; never raises into the application shutdown."""
    if jobs is None:
        return
    try:
        jobs.stop()
        if jobs.startup is not None and not jobs.startup.done():
            jobs.startup.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await jobs.startup
        await jobs.runtime.aclose()
    except Exception:
        logger.exception("cli_analytics: the analytics storage did not shut down cleanly")
