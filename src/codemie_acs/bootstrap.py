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

from dataclasses import dataclass
from typing import TYPE_CHECKING

from codemie_acs.service.mode import AcsMode

if TYPE_CHECKING:
    from fastapi import FastAPI

ACS_NAME_PREFIX = "acs_"
STARTUP_FAILED_METRIC = "acs_startup_steps_failed"
ROUTER_INCLUDED_MARKER = "acs_router_included"


@dataclass
class _InstallState:
    installed: bool = False


_state = _InstallState()


def is_acs_name(name: str) -> bool:
    return name.startswith(ACS_NAME_PREFIX)


def install(app: FastAPI | None = None) -> None:
    if app is not None:
        from codemie_acs.rest_api.security import acs_error_handler
        from codemie_acs.service.errors import AcsError

        app.add_exception_handler(AcsError, acs_error_handler)
        if not getattr(app.state, ROUTER_INCLUDED_MARKER, False):
            from codemie_acs.rest_api.routers import router

            app.include_router(router)
            setattr(app.state, ROUTER_INCLUDED_MARKER, True)
    if _state.installed:
        return
    from codemie_acs.legacy.adapter import LIST_ACCESS, LegacyAdapter
    from codemie_acs.service.facade import register_implementation
    from codemie_acs.service.native import NativeImplementation
    from codemie_acs.service.registry import shipped_registry

    unregistered = LIST_ACCESS.keys() - shipped_registry().typed
    if unregistered:
        raise RuntimeError(f"the legacy list access covers unregistered types {sorted(unregistered)}")
    register_implementation(AcsMode.LEGACY, LegacyAdapter())
    native = NativeImplementation()
    register_implementation(AcsMode.ACTIVATING, native)
    register_implementation(AcsMode.ENFORCE, native)
    _state.installed = True


def _startup_mode() -> AcsMode:
    from codemie.clients.postgres import get_session
    from codemie.configs.logger import logger
    from codemie_acs.repository.mode import read_mode_row

    try:
        with get_session() as session:
            row = read_mode_row(session)
        if row is not None:
            return AcsMode(row.mode)
        logger.warning("acs_startup_mode_unreadable: cause=mode row missing, treated_as=legacy, domain=acs")
    except Exception:
        logger.warning(
            "acs_startup_mode_unreadable: cause=mode read failed, treated_as=legacy, domain=acs", exc_info=True
        )
    return AcsMode.LEGACY


def run_startup_steps() -> None:
    from codemie.configs.logger import logger
    from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService
    from codemie_acs.service.registry import shipped_registry
    from codemie_acs.service.registry.sync import sync, wait

    registry = shipped_registry()
    try:
        sync(registry)
        wait(registry.revision)
    except Exception:
        mode = _startup_mode()
        if mode is not AcsMode.LEGACY:
            raise
        logger.error(f"{STARTUP_FAILED_METRIC}: mode={mode}, domain=acs", exc_info=True)
        BaseMonitoringService.send_count_metric(name=STARTUP_FAILED_METRIC)
