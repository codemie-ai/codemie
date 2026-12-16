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

"""Redis URL of the workflow recovery service."""

from __future__ import annotations

from urllib.parse import quote

from codemie.configs.config import Config


def build_redis_url(cfg: Config) -> str:
    """Return WORKFLOW_RECOVERY_REDIS_URL when set, else a URL built from the usual REDIS_* settings.

    ssl_cert_reqs is added for rediss:// only: redis-py raises TypeError at connect for it on redis://.
    """
    if cfg.WORKFLOW_RECOVERY_REDIS_URL and cfg.WORKFLOW_RECOVERY_REDIS_URL.strip():
        return cfg.WORKFLOW_RECOVERY_REDIS_URL.strip()
    scheme = "rediss" if cfg.REDIS_SSL else "redis"
    auth = f":{quote(cfg.REDIS_PASSWORD, safe='')}@" if cfg.REDIS_PASSWORD else ""
    url = f"{scheme}://{auth}{cfg.REDIS_HOST}:{cfg.REDIS_PORT}/{cfg.REDIS_DB}"
    if cfg.REDIS_SSL:
        url += f"?ssl_cert_reqs={quote(cfg.REDIS_SSL_CERT_REQS, safe='')}"
    return url
