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

"""Starts and stops the workflow recovery service of codemie-enterprise. Fails open: the backend always runs."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from pydantic import ValidationError

from codemie.configs import config, logger
from codemie.enterprise import loader
from codemie.enterprise import workflow_recovery as workflow_recovery_flag
from codemie.enterprise.workflow_recovery_service.port import BackendRecoveryPort
from codemie.enterprise.workflow_recovery_service.redis_url import build_redis_url
from codemie.enterprise.workflow_recovery_service.validation import validate_settings
from codemie.workflows.execution_registry import execution_registry

if TYPE_CHECKING:
    from fastapi import FastAPI
    from codemie_enterprise.workflow_recovery import PodHeartbeatReader, WorkflowRecoveryService

# The one copy of the running service and its heartbeat reader; both are None when recovery is off.
_workflow_recovery_service: WorkflowRecoveryService | None = None
_heartbeat_reader: PodHeartbeatReader | None = None

START_TIMEOUT_SECONDS = 30
STOP_TIMEOUT_SECONDS = 30


def _off(reason: str) -> None:
    logger.info(f"Workflow recovery off: {reason}")


def _build_settings():
    redis_url = build_redis_url(config)
    settings = loader.WorkflowRecoverySettings(
        heartbeat_interval=config.PLATFORM_HEARTBEAT_INTERVAL_SECONDS,
        pod_dead_after=config.PLATFORM_HEARTBEAT_POD_DEAD_AFTER_SECONDS,
        retention=config.PLATFORM_HEARTBEAT_RETENTION_SECONDS,
        detector_interval=config.WORKFLOW_RECOVERY_DETECTOR_INTERVAL_SECONDS,
        launcher_interval=config.WORKFLOW_RECOVERY_LAUNCHER_INTERVAL_SECONDS,
        lease_renew_interval=config.WORKFLOW_RECOVERY_LEASE_RENEW_INTERVAL_SECONDS,
        lease_stale_after=config.WORKFLOW_RECOVERY_LEASE_STALE_AFTER_SECONDS,
        progress_write_interval=config.WORKFLOW_RECOVERY_PROGRESS_WRITE_INTERVAL_SECONDS,
        max_launches_per_pass=config.WORKFLOW_RECOVERY_MAX_LAUNCHES_PER_PASS,
        max_concurrent_executions_per_pod=config.WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD,
        jitter=config.WORKFLOW_RECOVERY_JITTER,
        mass_orphan_threshold=config.WORKFLOW_RECOVERY_MASS_ORPHAN_THRESHOLD,
        inline_max_wait=config.WORKFLOW_RECOVERY_INLINE_MAX_WAIT_SECONDS,
        default_max_attempts=config.WORKFLOW_RECOVERY_DEFAULT_MAX_ATTEMPTS,
        leader_lock_ttl=config.WORKFLOW_RECOVERY_LEADER_LOCK_TTL_SECONDS,
        leader_lock_renew_interval=config.WORKFLOW_RECOVERY_LEADER_LOCK_RENEW_INTERVAL_SECONDS,
        drain_window=config.WORKFLOW_RECOVERY_DRAIN_WINDOW_SECONDS,
        record_retention=config.WORKFLOW_RECOVERY_RETENTION_SECONDS,
        missing_record_action=config.WORKFLOW_RECOVERY_MISSING_RECORD_ACTION,
        redis=loader.RecoveryRedisSettings(
            url=redis_url, operation_timeout=config.WORKFLOW_RECOVERY_REDIS_OPERATION_TIMEOUT_SECONDS
        ),
    )
    return settings, redis_url


def _build_redis_client(settings):
    """One client for the service, the record store and the heartbeat reader. Same timeouts as the package builds."""
    import redis  # deferred: the app must start without the redis package when recovery is off

    timeout = settings.redis.operation_timeout
    return redis.Redis.from_url(
        settings.redis.url.get_secret_value(), socket_timeout=timeout, socket_connect_timeout=timeout
    )


def _redis_endpoint(redis_url: str) -> str:
    """Host and port only: the URL can hold a password."""
    try:
        parsed = urlparse(redis_url)
        return f"{parsed.hostname}:{parsed.port}"
    except ValueError:
        return "unparsed"


async def start_workflow_recovery(flag_enabled: bool) -> WorkflowRecoveryService | None:
    """Start the recovery service when the flag is on. Return None, and log why, on any failure."""
    started = await _start(flag_enabled)
    return None if started is None else started[0]


async def _start(flag_enabled: bool) -> tuple[WorkflowRecoveryService, PodHeartbeatReader] | None:  # noqa: PLR0911  # one early return per disabled, missing or failed step
    if not flag_enabled:
        _off("flag off")
        return None
    if not loader.HAS_WORKFLOW_RECOVERY:
        _off("package missing")
        return None

    invalid = validate_settings(config)
    if invalid:
        _off(f"invalid settings: {', '.join(invalid)}")
        return None

    try:
        settings, redis_url = _build_settings()
    except ValidationError as e:
        names = sorted({".".join(str(part) for part in err["loc"]) for err in e.errors()})
        _off(f"invalid settings: {', '.join(names)}")
        return None
    except Exception as e:
        _off(f"invalid settings ({type(e).__name__})")
        return None

    service = None
    try:
        client = _build_redis_client(settings)
        service = loader.WorkflowRecoveryService(settings, BackendRecoveryPort(), redis_client=client)
        reader = loader.PodHeartbeatReader(settings, client)
        started = await asyncio.wait_for(service.start(), START_TIMEOUT_SECONDS)
    except Exception as e:
        # Type only: messages can echo setting values.
        _off(f"start failed ({type(e).__name__})")
        if service is not None:
            # A partial start may hold tasks or connections.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(service.stop(), STOP_TIMEOUT_SECONDS)
        return None

    if not started:
        # start() returns False when it was superseded by stop().
        _off("start returned False (superseded by stop)")
        with contextlib.suppress(Exception):
            await asyncio.wait_for(service.stop(), STOP_TIMEOUT_SECONDS)
        return None

    logger.info(f"Workflow recovery service started (redis {_redis_endpoint(redis_url)})")
    return service, reader


async def stop_workflow_recovery(service: WorkflowRecoveryService | None) -> None:
    """Stop the service within a time bound; a missing service is not an error and a failure is only logged."""
    if service is None:
        return
    try:
        await asyncio.wait_for(service.stop(), STOP_TIMEOUT_SECONDS)
    except Exception as e:
        logger.error(f"Error stopping workflow recovery service ({type(e).__name__})")


def enable_execution_registry(enabled: bool) -> None:
    """Turn run counting on or off for this process; warn when the per-pod limit is counted per worker process."""
    execution_registry.set_enabled(enabled)
    if enabled and config.WORKERS > 1:
        logger.warning(
            "Workflow recovery: WORKFLOW_MAX_CONCURRENT_EXECUTIONS_PER_POD is counted per process, "
            "and WORKERS runs more than one process in this pod"
        )


def get_workflow_recovery_service() -> WorkflowRecoveryService | None:
    """Return the running recovery service, or None when the flag is off, the package is missing or start failed."""
    return _workflow_recovery_service


def get_heartbeat_reader() -> PodHeartbeatReader | None:
    """Return the heartbeat reader of the running service, or None when there is no service."""
    return _heartbeat_reader


async def attach_workflow_recovery(_app: FastAPI) -> None:
    """Read the recovery flag once and start the service. A flag change needs a restart."""
    global _workflow_recovery_service, _heartbeat_reader
    flag_enabled = workflow_recovery_flag.is_workflow_recovery_enabled()
    # Before the start: a failed start must leave run counting on.
    enable_execution_registry(flag_enabled)
    started = await _start(flag_enabled)
    _workflow_recovery_service, _heartbeat_reader = started if started is not None else (None, None)


async def detach_workflow_recovery(_app: FastAPI) -> None:
    """Stop the service started by attach_workflow_recovery, if any."""
    global _workflow_recovery_service, _heartbeat_reader
    service, _workflow_recovery_service, _heartbeat_reader = _workflow_recovery_service, None, None
    await stop_workflow_recovery(service)
