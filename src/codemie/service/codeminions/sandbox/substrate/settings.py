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


"""Settings of the CodeMinions Substrate provider and its static readiness verdict.

``SubstrateEnv`` reads the provider's ``CODEMINIONS_SUBSTRATE_*`` and ``CODEMINIONS_ROUTER_*`` environment
variables (and the same env files as ``Config``); the global ``Config`` does not hold them.
Every reason is a fixed sentence naming one setting, never a configured value.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from codemie.configs.config import Config
from codemie.service.codeminions.channel.client import DEFAULT_TIMING

# Atespace placeholder that no real tenant owns; running against it is refused.
SENTINEL_ATESPACE = "cm-unowned-sentinel"
_SUPPORTED_VERSION = re.compile(r"v1\.0\.\d+")
_PREFIX = "CODEMINIONS_SUBSTRATE_"
_DEFAULT_DEADLINES = {"READ_DEADLINE_S": 10, "MUTATION_DEADLINE_S": 30, "PROBE_DEADLINE_S": 3, "REPROBE_INTERVAL_S": 30}
# The router timing defaults have one source, the channel's DEFAULT_TIMING.
ROUTER_DEFAULTS = {
    "WAIT_MARGIN_S": int(DEFAULT_TIMING.wait_margin_s),
    "REQUEST_TIMEOUT_S": int(DEFAULT_TIMING.request_timeout_s),
    "POOL_SIZE": DEFAULT_TIMING.pool_size,
    "POOL_TIMEOUT_S": int(DEFAULT_TIMING.pool_timeout_s),
}


class SubstrateEnv(BaseSettings):
    """The provider's environment variables: names, types and defaults as they were in ``Config``."""

    # An empty endpoint turns the adapter off.
    # Substrate ateapi gRPC endpoint, host:port.
    CODEMINIONS_SUBSTRATE_ENDPOINT: str = ""
    # Atespace that owns the sessions. Must be set to a real atespace, never the unowned sentinel.
    CODEMINIONS_SUBSTRATE_ATESPACE: str = ""
    # Sandbox template the sessions are created from.
    CODEMINIONS_SUBSTRATE_TEMPLATE: str = ""
    # Path of the CA certificate that signs the Substrate server certificate.
    CODEMINIONS_SUBSTRATE_CA_PATH: str = ""
    # One PEM file holding the client certificate chain and a PKCS8 private key.
    CODEMINIONS_SUBSTRATE_BUNDLE_PATH: str = ""
    # Server name to verify in the Substrate certificate when it differs from the endpoint host.
    CODEMINIONS_SUBSTRATE_TLS_SERVER_NAME: str = ""
    # Declared Substrate release, v1.0.<patch>. Other releases are refused.
    CODEMINIONS_SUBSTRATE_VERSION: str = ""
    # Seconds allowed for a read call, a mutating call and a readiness probe.
    CODEMINIONS_SUBSTRATE_READ_DEADLINE_S: int = _DEFAULT_DEADLINES["READ_DEADLINE_S"]
    CODEMINIONS_SUBSTRATE_MUTATION_DEADLINE_S: int = _DEFAULT_DEADLINES["MUTATION_DEADLINE_S"]
    CODEMINIONS_SUBSTRATE_PROBE_DEADLINE_S: int = _DEFAULT_DEADLINES["PROBE_DEADLINE_S"]
    # Seconds between readiness probes. Keep the probe deadline well below it.
    CODEMINIONS_SUBSTRATE_REPROBE_INTERVAL_S: int = _DEFAULT_DEADLINES["REPROBE_INTERVAL_S"]
    # Base URL of the CodeMie router that sandboxes call back to.
    CODEMINIONS_ROUTER_BASE_URL: str = ""
    # TLS material for the router client: CA bundle, client bundle and the server name to verify.
    CODEMINIONS_ROUTER_CA_PATH: str = ""
    CODEMINIONS_ROUTER_BUNDLE_PATH: str = ""
    CODEMINIONS_ROUTER_TLS_SERVER_NAME: str = ""
    # Seconds added to a long poll's wait. Wait plus margin must stay below the router's 300 s route timeout.
    CODEMINIONS_ROUTER_WAIT_MARGIN_S: int = ROUTER_DEFAULTS["WAIT_MARGIN_S"]
    # Seconds allowed for a hello, messages, ack or health call to the router.
    CODEMINIONS_ROUTER_REQUEST_TIMEOUT_S: int = ROUTER_DEFAULTS["REQUEST_TIMEOUT_S"]
    # Router client connection pool size and the seconds to wait for a free connection.
    CODEMINIONS_ROUTER_POOL_SIZE: int = ROUTER_DEFAULTS["POOL_SIZE"]
    CODEMINIONS_ROUTER_POOL_TIMEOUT_S: int = ROUTER_DEFAULTS["POOL_TIMEOUT_S"]

    model_config = SettingsConfigDict(env_file=Config.model_config["env_file"], extra="ignore")


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _seconds(value: object, name: str) -> float:
    default = _DEFAULT_DEADLINES[name]
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return default
    # Rejects nan, inf and non-positive values; bool is a number to float() but never a duration.
    return seconds if 0 < seconds < float("inf") and not isinstance(value, bool) else default


@dataclass(frozen=True)
class SubstrateSettings:
    endpoint: str
    atespace: str
    template: str
    ca_path: str
    bundle_path: str
    tls_server_name: str
    version: str
    read_deadline_s: float
    mutation_deadline_s: float
    probe_deadline_s: float
    reprobe_interval_s: float
    router_base_url: str

    @classmethod
    def load(cls) -> SubstrateSettings:
        """Read the provider's environment; a malformed value raises (pydantic ``ValidationError``)."""
        return cls.from_env(SubstrateEnv())

    @classmethod
    def from_env(cls, env: SubstrateEnv) -> SubstrateSettings:
        return cls(
            endpoint=_text(env.CODEMINIONS_SUBSTRATE_ENDPOINT),
            atespace=_text(env.CODEMINIONS_SUBSTRATE_ATESPACE),
            template=_text(env.CODEMINIONS_SUBSTRATE_TEMPLATE),
            ca_path=_text(env.CODEMINIONS_SUBSTRATE_CA_PATH),
            bundle_path=_text(env.CODEMINIONS_SUBSTRATE_BUNDLE_PATH),
            tls_server_name=_text(env.CODEMINIONS_SUBSTRATE_TLS_SERVER_NAME),
            version=_text(env.CODEMINIONS_SUBSTRATE_VERSION),
            read_deadline_s=_seconds(env.CODEMINIONS_SUBSTRATE_READ_DEADLINE_S, "READ_DEADLINE_S"),
            mutation_deadline_s=_seconds(env.CODEMINIONS_SUBSTRATE_MUTATION_DEADLINE_S, "MUTATION_DEADLINE_S"),
            probe_deadline_s=_seconds(env.CODEMINIONS_SUBSTRATE_PROBE_DEADLINE_S, "PROBE_DEADLINE_S"),
            reprobe_interval_s=_seconds(env.CODEMINIONS_SUBSTRATE_REPROBE_INTERVAL_S, "REPROBE_INTERVAL_S"),
            router_base_url=_text(env.CODEMINIONS_ROUTER_BASE_URL),
        )


def _readable(path: str) -> bool:
    if not path:
        return False
    try:
        with Path(path).open("rb") as handle:
            handle.read(1)
    except OSError:
        return False
    return True


def static_verdict(s: SubstrateSettings) -> str | None:
    """Return why the adapter cannot run from settings alone, or None when they look usable."""
    if not s.endpoint:
        return _PREFIX + "ENDPOINT is not set"
    if not _SUPPORTED_VERSION.fullmatch(s.version):
        return _PREFIX + "VERSION is missing or is not a supported v1.0.x release"
    if not s.atespace or s.atespace == SENTINEL_ATESPACE:
        return _PREFIX + "ATESPACE is not set to an owned atespace"
    if not _readable(s.ca_path):
        return _PREFIX + "CA_PATH is not a readable file"
    if not _readable(s.bundle_path):
        return _PREFIX + "BUNDLE_PATH is not a readable file"
    return None
