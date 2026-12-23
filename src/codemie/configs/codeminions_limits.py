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


"""CodeMinions quota and grace settings.

Read per call: the admin setting in the published override snapshot first, then the customer config file, then the
default. A value that is not a positive integer is skipped, so a bad admin entry falls back to the file; a value
above LIMIT_STOP_GRACE_SECONDS_MAX reads as the maximum.
"""

from codemie.configs import component_resolution, config
from codemie.configs.component_settings import override_setting, yaml_setting
from codemie.configs.public_hosts import CODEMINIONS_COMPONENT_ID

LIMIT_STOP_GRACE_SECONDS_DEFAULT = 60
LIMIT_STOP_GRACE_SECONDS_MAX = 3600
LIMIT_STOP_GRACE_FIELD = "limitStopGraceSeconds"


def _positive_int(value: object) -> int | None:
    """``value`` as a positive integer, or None for anything else (a bool, a float, blank or non-numeric text)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isascii() and value.strip().isdigit():
        try:
            number = int(value.strip())
        except ValueError:
            return None
    else:
        return None
    return number if number > 0 else None


def read_limit_stop_grace_seconds() -> int:
    """Seconds an in-flight turn may finish after the cap: the admin setting, else the file, else the default."""
    raws = (
        override_setting(component_resolution.current_snapshot(), CODEMINIONS_COMPONENT_ID, LIMIT_STOP_GRACE_FIELD),
        yaml_setting(CODEMINIONS_COMPONENT_ID, LIMIT_STOP_GRACE_FIELD),
    )
    for raw in raws:
        seconds = _positive_int(raw)
        if seconds is not None:
            return min(seconds, LIMIT_STOP_GRACE_SECONDS_MAX)
    return LIMIT_STOP_GRACE_SECONDS_DEFAULT


PROJECT_CONCURRENCY = "projectConcurrencyLimit"
MEMBER_CONCURRENCY = "memberConcurrencyLimit"
PROJECT_HOURS = "projectComputeLimitHours"
MEMBER_HOURS = "memberComputeLimitHours"
WARNING_PERCENT = "computeWarningPercent"
WARNING_PERCENT_MAX = 99
USER_LIVE_MAX = "userLiveMax"

DEFAULTS = {
    PROJECT_CONCURRENCY: 10,
    MEMBER_CONCURRENCY: 3,
    PROJECT_HOURS: 1000,
    MEMBER_HOURS: 200,
    WARNING_PERCENT: 80,
}


def read_quotas() -> dict[str, int]:
    """Resolve all fields from one snapshot. An unset cross-project ceiling inherits the deployment setting."""
    overrides = component_resolution.current_snapshot().get(CODEMINIONS_COMPONENT_ID, {})
    values = {**DEFAULTS, USER_LIVE_MAX: config.CODEMINIONS_USER_LIVE_MAX}
    for key in values:
        for raw in (overrides.get(key), yaml_setting(CODEMINIONS_COMPONENT_ID, key)):
            number = _positive_int(raw)
            if number is not None and (key != WARNING_PERCENT or number <= WARNING_PERCENT_MAX):
                values[key] = number
                break
    return values
