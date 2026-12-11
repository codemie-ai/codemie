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

"""Internal mTLS listener of the integration gateway: a second uvicorn server that never blocks platform startup.

Everything that can fail (files, app wiring, TLS context, bind) runs before a task exists; a failure is logged by
setting name and error type and leaves the listener stopped. Certificates are read at start only.

Deployment precondition (AR-6): one gateway listener per pod. The socket is bound without SO_REUSEPORT, so with
WORKERS>1 only the first worker to bind serves the gateway, and that worker carries every decision and LLM stream of
the pod next to its share of the platform API. Run the backend with WORKERS=1 per pod (scale with pods), or accept that
one worker serves the gateway. Decisions and LLM calls share this worker's event loop; both are bounded without
waiting (`INTEGRATION_GATEWAY_MAX_IN_FLIGHT`, `INTEGRATION_GATEWAY_LLM_MAX_IN_FLIGHT`). The decisions' application-pool
share is `app_pool_budget`; LLM calls use the pool only for short pre-stream checks, never during the stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import socket
import ssl
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import serialization

from codemie.configs.logger import logger
from codemie.rest_api.integration_gateway_app import app_pool_budget, build_gateway_app
from codemie.service.integration_credentials.releaser import tms_refresh_mode
from codemie.service.codeminions.credentials import parse_bundle, parse_ca, read_file
from codemie.service.codeminions.sandbox.substrate.settings import SubstrateEnv

if TYPE_CHECKING:
    from codemie.configs.config import Config

HOST = "INTEGRATION_GATEWAY_LISTENER_HOST"
PORT = "INTEGRATION_GATEWAY_LISTENER_PORT"
BUNDLE = "INTEGRATION_GATEWAY_TLS_BUNDLE_PATH"
CLIENT_CA = "INTEGRATION_GATEWAY_CLIENT_CA_PATH"
CALLERS = "INTEGRATION_GATEWAY_CALLER_ISSUERS"
REQUIRED = (HOST, PORT, BUNDLE, CLIENT_CA, CALLERS)
_CODEMINIONS_CA = re.compile(r"CODEMINIONS_\w+_CA_PATH")
STOP_TIMEOUT_S = 10
GRACEFUL_SHUTDOWN_S = 5


class _Server(uvicorn.Server):
    """Leaves the process signal handlers to the main server; the lifespan stops this one."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class GatewayListener:
    def __init__(
        self,
        server: uvicorn.Server,
        sock: socket.socket,
        on_stop: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.server = server
        self.sock = sock
        self._on_stop = on_stop
        self._stopping = False
        self.task = asyncio.create_task(self._serve(), name="integration_gateway_listener")
        self.task.add_done_callback(self._ended)

    async def _serve(self) -> None:
        try:
            await self.server.serve(sockets=[self.sock])
        # SystemExit must be caught and logged: a listener failure must never end the process
        except (SystemExit, Exception) as e:  # noqa: BLE001  # NOSONAR(S5754)
            logger.error(f"Integration gateway listener failed: error_type={type(e).__name__}")

    def _ended(self, task: asyncio.Task) -> None:  # noqa: ARG002  # protocol method signature
        if not self._stopping:
            logger.error("Integration gateway listener ended unexpectedly")

    async def stop(self) -> None:
        self._stopping = True
        self.server.should_exit = True
        if not self.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self.task), timeout=STOP_TIMEOUT_S)
            except TimeoutError:
                logger.warning("Integration gateway listener did not stop in time; cancelled")
                self.task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.task
        if self._on_stop is not None:
            on_stop, self._on_stop = self._on_stop, None
            try:
                await on_stop()  # seam tasks that outlived their decision
            except Exception as e:  # noqa: BLE001 - stop never raises; the error type is logged
                logger.warning(f"Integration gateway decisions did not close: error_type={type(e).__name__}")
        self.sock.close()


def _fail(setting: str, error: BaseException) -> None:
    logger.error(f"Integration gateway listener not started: setting={setting} error_type={type(error).__name__}")


def _ders(pem: bytes) -> set[bytes]:
    return {c.public_bytes(serialization.Encoding.DER) for c in x509.load_pem_x509_certificates(pem)}


def _shared_codeminions_ca(client_ca: bytes) -> str | None:
    """The CODEMINIONS_*_CA_PATH setting whose file shares a certificate with the client CA, if any.

    The CodeMinions CA paths are declared on ``SubstrateEnv``, not on the platform ``Config``: they are read from it,
    the way the sandbox provider loads them."""
    mine = _ders(client_ca)
    env = SubstrateEnv()
    for name in sorted(n for n in type(env).model_fields if _CODEMINIONS_CA.fullmatch(n)):
        path = getattr(env, name)
        if not path:
            continue
        try:
            other = _ders(read_file(path, name))
        except Exception:  # noqa: BLE001, S112 - an unusable CodeMinions file is CodeMinions' own startup concern
            continue
        if mine & other:
            return name
    return None


def _log_not_after(chain: bytes, client_ca: bytes) -> None:
    """Log the notAfter dates; an already expired one is an error naming its setting (every handshake fails)."""
    leaf = x509.load_pem_x509_certificates(chain)[0].not_valid_after_utc
    ca = min(c.not_valid_after_utc for c in x509.load_pem_x509_certificates(client_ca))
    logger.info(
        f"Integration gateway listener certificates: {BUNDLE} not_after={leaf.date()} {CLIENT_CA} not_after={ca.date()}"
    )
    now = datetime.now(UTC)
    for setting, not_after in ((BUNDLE, leaf), (CLIENT_CA, ca)):
        if not_after <= now:
            logger.error(f"Integration gateway listener certificate expired: setting={setting} not_after={not_after}")


def _warn_pool_size(cfg: Config) -> None:
    pool = getattr(cfg, "PG_POOL_SIZE", None)
    overflow = getattr(cfg, "PG_MAX_OVERFLOW", None)
    if not isinstance(pool, int) or not isinstance(overflow, int):
        return
    budget = app_pool_budget(cfg)
    if budget >= pool + overflow:
        logger.warning(
            "Integration gateway may wait for an application database connection: the app-pool budget "
            f"INTEGRATION_GATEWAY_MAX_IN_FLIGHT + decision notes + fast-lane database workers = {budget} "
            f"is not below PG_POOL_SIZE={pool} + PG_MAX_OVERFLOW={overflow}"
        )


def _bind(host: str, port: int) -> socket.socket:
    # create_server sets SO_REUSEADDR on POSIX and no SO_REUSEPORT: with WORKERS>1 the first worker to bind serves.
    sock = socket.create_server((host, port), reuse_port=False)
    sock.setblocking(False)
    return sock


# must run on the event loop: calls get_running_loop / create_task
async def start_gateway_listener(cfg: Config) -> GatewayListener | None:  # NOSONAR(S7503)
    """Start the listener, or log by setting name and return None; never raises, never exits the process."""
    missing = [name for name in REQUIRED if not getattr(cfg, name, None)]
    if len(missing) == len(REQUIRED):
        logger.info("Integration gateway listener not configured")
        return None
    if missing:
        logger.error(f"Integration gateway listener not started: setting={missing[0]} is not set")
        return None
    host, port = cfg.INTEGRATION_GATEWAY_LISTENER_HOST, cfg.INTEGRATION_GATEWAY_LISTENER_PORT
    bundle_path, ca_path = cfg.INTEGRATION_GATEWAY_TLS_BUNDLE_PATH, cfg.INTEGRATION_GATEWAY_CLIENT_CA_PATH
    setting = BUNDLE
    try:
        chain, _key = parse_bundle(read_file(bundle_path, BUNDLE), BUNDLE)
        setting = CLIENT_CA
        client_ca = parse_ca(read_file(ca_path, CLIENT_CA), CLIENT_CA)
        shared = _shared_codeminions_ca(client_ca)
        if shared:
            logger.error(f"Integration gateway listener not started: setting={CLIENT_CA} equals setting={shared}")
            return None
        setting = CALLERS
        app = build_gateway_app(cfg)
        if app is None:
            logger.error(
                "Integration gateway listener not started: build_gateway_app gave no app; see the previous error"
            )
            return None
        setting = f"{BUNDLE}/{CLIENT_CA}"
        # A single PEM bundle holds the chain and the key; load_cert_chain reads each from the same file.
        config = uvicorn.Config(
            app,
            lifespan="off",
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
            ssl_certfile=bundle_path,
            ssl_keyfile=bundle_path,
            ssl_ca_certs=ca_path,
            ssl_cert_reqs=ssl.CERT_REQUIRED,
        )
        config.load()
        setting = PORT
        sock = _bind(host, port)
    except Exception as e:  # noqa: BLE001 - never blocks platform startup; the error type is logged
        _fail(setting, e)
        return None
    _log_not_after(chain, client_ca)
    _warn_pool_size(cfg)
    decider = getattr(app.state, "decider", None)
    listener = GatewayListener(_Server(config), sock, on_stop=decider.aclose if decider is not None else None)
    logger.info(f"Integration gateway listener started on port {port}")
    # One line per pod, no secrets: the stand R1 check reads the mode from each backend pod's log.
    logger.info(f"integration gateway: token refresh lock={tms_refresh_mode(cfg)}")
    return listener
