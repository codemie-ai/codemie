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

"""The ``agent_load_timeout_s`` of ``session.start``: how long the host may take to load the agent."""

from __future__ import annotations

from codemie.configs import config
from codemie.configs.logger import logger

AGENT_LOAD_TIMEOUT_DEFAULT_S = 900
AGENT_LOAD_TIMEOUT_MAX_S = 3600


def agent_load_timeout_s() -> int:
    """``CODEMINIONS_AGENT_LOAD_TIMEOUT_S``: a whole number of seconds from 1 to ``AGENT_LOAD_TIMEOUT_MAX_S``; any
    other value is the default, logged."""
    value = config.CODEMINIONS_AGENT_LOAD_TIMEOUT_S
    if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= AGENT_LOAD_TIMEOUT_MAX_S:
        return value
    logger.warning(
        f"CODEMINIONS_AGENT_LOAD_TIMEOUT_S must be a whole number from 1 to {AGENT_LOAD_TIMEOUT_MAX_S}; "
        f"using {AGENT_LOAD_TIMEOUT_DEFAULT_S}"
    )
    return AGENT_LOAD_TIMEOUT_DEFAULT_S
