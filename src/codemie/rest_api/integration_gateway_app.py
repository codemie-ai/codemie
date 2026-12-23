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

"""Wiring of the internal integration-gateway app: verifiers, caller kinds, catalogue and the CodeMie releaser."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import FastAPI

from codemie.configs.logger import logger
from codemie.core.thread_context import ContextExecutor
from codemie.enterprise.litellm import is_litellm_enabled
from codemie.rest_api.routers.integration_gateway_alerts import make_alerts_router
from codemie.rest_api.routers.integration_gateway_authz import make_authz_router
from codemie.rest_api.routers.integration_gateway_llm import LlmInFlightBound, make_llm_router
from codemie.rest_api.security.gateway_caller_verifier import (
    ALLOWED_KEYS,
    SETTING_NAME,
    build_caller_verifiers,
)
from codemie.rest_api.security.jwks.runtime import parse_trusted_issuers
from codemie.service.codeminions.credentials import ca_context, parse_ca, read_file
from codemie.service.integration_audit.batch_sink import BatchingAuditSink
from codemie.service.integration_audit.sink import ALERT_MAX_IN_FLIGHT, PostgresAuditSink
from codemie.service.integration_credentials.releaser import CodeMieReleaser
from codemie.service.integration_gateway.adapters.agentgateway.mapping import ADAPTER as AGENTGATEWAY_ADAPTER
from codemie.service.integration_gateway.callers import CallerKinds
from codemie.service.integration_gateway.catalogue import load_catalogue
from codemie.service.integration_gateway.decide import FAST_DB_WORKERS, NOTE_MAX_IN_FLIGHT, Decider
from codemie.service.integration_gateway.lanes import Lane, LaneName
from codemie.service.integration_gateway.protocol_registry import PROTOCOLS
from codemie.service.integration_gateway.public_hosts import customer_public_hosts

if TYPE_CHECKING:
    from codemie.configs.config import Config

USER_ISSUERS_SETTING = "JWKS_TRUSTED_ISSUERS"
CALLER_CA_SETTING = "INTEGRATION_GATEWAY_CALLER_CA_PATH"
CATALOGUE_NAME = "integration gateway catalogue"
FAST_DB_THREAD_PREFIX = "gateway-fast-db"


def app_pool_budget(cfg: Config) -> int:
    """The gateway's share of the application connection pool (AR-5), stated in one place.

    Each counted user holds at most one app-pool connection at a time:
    - decisions, `INTEGRATION_GATEWAY_MAX_IN_FLIGHT`: caller resolution, approval lookup and the approval claim, each a
      short transaction of its own (the claim is committed before the audit write, which uses the audit pool);
    - decision notes, `NOTE_MAX_IN_FLIGHT`: best-effort `gateway.decision` appends after the answer;
    - fast-lane database workers, `FAST_DB_WORKERS`: a fast-lane decision reads only on that executor's threads, so
      they bound its connections whatever `INTEGRATION_GATEWAY_FAST_MAX_IN_FLIGHT` is; its notes hold none.
    LLM calls (`INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT`) are not counted: they hold the app pool only for short
    pre-stream checks (caller resolution, user load, project membership) and, on a LiteLLM budget refusal, one
    throttled `llm.refused` append (awaited up to 2 s before the error is relayed), each a transaction of its own, one
    at a time; they hold no connection during the stream, so their bound follows the LLM proxy client, not the pool.
    The 2 s bounds the wait, not the append: a timed-out append runs on in its worker thread and may hold its
    connection and the session counter lock past the response, until its transaction ends.
    The sum is a worst case: every decision, note and fast worker holding a connection at the same moment; in practice a
    decision holds one only for its short transactions. The audit writes use their own pool (`audit_pool_size`).
    Platform requests of the same worker share the app pool too, so the listener warns when this budget is not below
    the pool's capacity, `PG_POOL_SIZE + PG_MAX_OVERFLOW` (the overflow the app engine is built with, AR-23).
    """
    return cfg.INTEGRATION_GATEWAY_MAX_IN_FLIGHT + NOTE_MAX_IN_FLIGHT + FAST_DB_WORKERS


def audit_pool_size(cfg: Config) -> int:
    """The audit engine's own pool: one connection per integration-lane decision and per alert write in flight, plus
    the one the fast lane's batch writer keeps. One engine serves both sinks, so it has this size whichever writes
    first."""
    return cfg.INTEGRATION_GATEWAY_MAX_IN_FLIGHT + ALERT_MAX_IN_FLIGHT + 1


def _fail(setting: str, error: BaseException) -> None:
    logger.error(f"Integration gateway not started: setting={setting} error_type={type(error).__name__}")


def _normalised(url: Any) -> str | None:
    """Lower-case scheme and host, no trailing slash; None for a non-string or empty value."""
    if not isinstance(url, str) or not url.strip():
        return None
    parts = urlsplit(url.strip())
    return parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower()).geturl().rstrip("/")


def _identities(items: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    """Normalised issuers and normalised key sources (jwks_uri and discovery_url) of a trusted-issuer list."""
    issuers = {n for n in (_normalised(i.get("issuer")) for i in items) if n}
    sources = {n for i in items for key in ("jwks_uri", "discovery_url") if (n := _normalised(i.get(key)))}
    return issuers, sources


def _check_overlap(cfg: Config, caller_items: list[dict[str, Any]]) -> bool:
    """True when no caller issuer or key source is also a user-auth one; logs and returns False otherwise."""
    if not (cfg.JWKS_TRUSTED_ISSUERS or "").strip():
        return True
    try:
        user_items = parse_trusted_issuers(cfg.JWKS_TRUSTED_ISSUERS, USER_ISSUERS_SETTING)
    except Exception as e:  # noqa: BLE001 - never raises; the error type is logged
        _fail(USER_ISSUERS_SETTING, e)
        return False
    caller_issuers, caller_sources = _identities(caller_items)
    user_issuers, user_sources = _identities(user_items)
    if caller_issuers & user_issuers or caller_sources & user_sources:
        logger.error(f"Integration gateway not started: setting={SETTING_NAME} overlaps setting={USER_ISSUERS_SETTING}")
        return False
    return True


def _register_kinds(
    caller_items: list[dict[str, Any]], fast_executor: ContextExecutor
) -> tuple[CallerKinds, dict[str, str]] | None:
    """The registered kinds and the LLM token location they configure (empty: the router's defaults); a kind reads its
    fast-lane requests on `fast_executor`."""
    kinds = CallerKinds()
    location: dict[str, str] = {}
    from codemie.service.codeminions.gateway_caller_kind import register_sandbox_kind

    if (token_location := register_sandbox_kind(kinds, fast_executor=fast_executor)) is not None:
        location = {"token_header": token_location[0], "token_scheme": token_location[1]}
    missing = {i.get("kind") for i in caller_items if not kinds.registered(str(i.get("kind")))}
    if missing:
        logger.error(f"Integration gateway not started: setting={SETTING_NAME} has a kind with no implementation")
        return None
    return kinds, location


def build_gateway_app(cfg: Config) -> FastAPI | None:  # noqa: PLR0911  # one early return per distinct outcome
    """Wire the internal gateway app; None (and a log naming the setting) keeps the listener stopped."""
    try:
        caller_items = parse_trusted_issuers(
            cfg.INTEGRATION_GATEWAY_CALLER_ISSUERS, SETTING_NAME, allowed_keys=ALLOWED_KEYS
        )
    except Exception as e:  # noqa: BLE001
        _fail(SETTING_NAME, e)
        return None
    if not _check_overlap(cfg, caller_items):
        return None
    verify = None
    if path := cfg.INTEGRATION_GATEWAY_CALLER_CA_PATH.strip():
        try:  # read once at start: a rotated file needs a restart
            verify = ca_context(parse_ca(read_file(path, CALLER_CA_SETTING), CALLER_CA_SETTING), CALLER_CA_SETTING)
        except Exception as e:  # noqa: BLE001 - only the setting and the error type are logged
            _fail(CALLER_CA_SETTING, e)
            return None
    try:
        verifiers = build_caller_verifiers(cfg.INTEGRATION_GATEWAY_CALLER_ISSUERS, verify=verify)
    except Exception as e:  # noqa: BLE001
        _fail(SETTING_NAME, e)
        return None
    # Never shut down, like the releaser's pool: threads start on first use and are joined at interpreter exit.
    fast_executor = ContextExecutor(
        max_workers=FAST_DB_WORKERS, thread_name_prefix=FAST_DB_THREAD_PREFIX, keep_time=True
    )
    registered = _register_kinds(caller_items, fast_executor)
    if registered is None:
        return None
    kinds, llm_token_location = registered
    try:
        catalogue = load_catalogue(path_classes=PROTOCOLS.handlers)
    except Exception as e:  # noqa: BLE001
        _fail(CATALOGUE_NAME, e)
        return None
    sink = PostgresAuditSink(pool_size=audit_pool_size(cfg))  # lazy: no connection is made, and none probed, at start
    fast_lane = Lane(
        LaneName.FAST,
        asyncio.Semaphore(cfg.INTEGRATION_GATEWAY_FAST_MAX_IN_FLIGHT),
        cfg.INTEGRATION_GATEWAY_FAST_WAIT_MS / 1000,
        BatchingAuditSink(sink),
    )
    decider = Decider(
        catalogue=catalogue,
        verifier=verifiers["gateway"],
        kinds=kinds,
        releaser=CodeMieReleaser(max_workers=cfg.INTEGRATION_GATEWAY_MAX_IN_FLIGHT),
        audit=sink,
        max_in_flight=cfg.INTEGRATION_GATEWAY_MAX_IN_FLIGHT,
        public_hosts=customer_public_hosts,
        fast_lane=fast_lane,
    )
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.decider = decider  # the listener closes it on stop
    app.include_router(make_authz_router(decider, AGENTGATEWAY_ADAPTER))
    app.include_router(make_alerts_router(sink, kinds))
    if is_litellm_enabled():
        app.include_router(make_llm_router(verifiers["llm"], kinds, **llm_token_location))
        app.add_middleware(LlmInFlightBound, limit=cfg.INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT)
    return app
