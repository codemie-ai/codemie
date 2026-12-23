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

from codemie.configs.logger import logger
from codemie.service.monitoring.base_monitoring_service import BaseMonitoringService

NAME_PREFIX = "acs_"


def alarm(event: str, **fields: object) -> None:
    name = f"{NAME_PREFIX}{event}"
    details = "".join(f"{key}={value}, " for key, value in fields.items())
    logger.error(f"{name}: {details}domain=acs")
    BaseMonitoringService.send_count_metric(name=name)
