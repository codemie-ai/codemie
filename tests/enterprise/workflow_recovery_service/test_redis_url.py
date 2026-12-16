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

import ssl

from redis import Redis
from redis.connection import SSLConnection

from codemie.configs.config import Config
from codemie.enterprise.workflow_recovery_service.redis_url import build_redis_url


def _cfg(**kw) -> Config:
    return Config(_env_file=None, **kw)


def test_set_url_passes_alone() -> None:
    cfg = _cfg(WORKFLOW_RECOVERY_REDIS_URL="redis://other:1/2", REDIS_HOST="ignored", REDIS_SSL=True)
    assert build_redis_url(cfg) == "redis://other:1/2"


def test_plain_without_password() -> None:
    assert (
        build_redis_url(_cfg(REDIS_HOST="h", REDIS_PORT=6380, REDIS_DB=3, REDIS_PASSWORD="", REDIS_SSL=False))
        == "redis://h:6380/3"
    )


def test_password_is_quoted_and_no_cert_reqs_for_plain() -> None:
    url = build_redis_url(
        _cfg(REDIS_HOST="h", REDIS_PASSWORD="p@s/s:w", REDIS_SSL=False, REDIS_SSL_CERT_REQS="required")
    )
    assert url == "redis://:p%40s%2Fs%3Aw@h:6379/0"
    assert "ssl_cert_reqs" not in url


def test_ssl_adds_cert_reqs_and_client_uses_ssl_connection() -> None:
    url = build_redis_url(_cfg(REDIS_HOST="h", REDIS_SSL=True, REDIS_SSL_CERT_REQS="required", REDIS_PASSWORD="x"))
    assert url.startswith("rediss://:x@h:6379/0")
    client = Redis.from_url(url)
    pool = client.connection_pool
    assert pool.connection_class is SSLConnection
    assert pool.make_connection().cert_reqs == ssl.CERT_REQUIRED


def test_plain_url_client_builds_without_connecting() -> None:
    client = Redis.from_url(build_redis_url(_cfg(REDIS_SSL=False, REDIS_SSL_CERT_REQS="none")))
    assert client.connection_pool.connection_class is not SSLConnection
