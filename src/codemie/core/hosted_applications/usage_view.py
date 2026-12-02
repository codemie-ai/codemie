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

"""The two views of an application's Usage tab: their UTC windows and bucket axes.

``daily_30d`` is the last 30 calendar days by day (today included); ``weekly_6m`` is the last 6 months by ISO week
(Monday to Sunday), starting on the Monday of the week that holds today minus 182 days. A window always starts on a
bucket start, so the tiles and the histogram cover exactly the same time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

View = Literal["daily_30d", "weekly_6m"]
Interval = Literal["day", "week"]

DAILY_DAYS = 30
WEEKLY_LOOKBACK_DAYS = 182


@dataclass(frozen=True)
class ViewWindow:
    view: View
    interval: Interval
    start: datetime
    end: datetime


def _midnight(moment: datetime) -> datetime:
    return moment.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def _monday(moment: datetime) -> datetime:
    midnight = _midnight(moment)
    return midnight - timedelta(days=midnight.weekday())


def _step(interval: Interval) -> timedelta:
    return timedelta(days=1 if interval == "day" else 7)


def view_window(view: View, now: datetime) -> ViewWindow:
    """The window of ``view`` ending at ``now``."""
    now = now.astimezone(UTC)
    interval: Interval = "day" if view == "daily_30d" else "week"
    if view == "daily_30d":
        start = _midnight(now) - timedelta(days=DAILY_DAYS - 1)
    else:
        start = _monday(now - timedelta(days=WEEKLY_LOOKBACK_DAYS))
    return ViewWindow(view, interval, start, now)


def bucket_starts(window: ViewWindow) -> list[datetime]:
    """Start of every bucket from the window start through the one holding its end (UTC midnights)."""
    starts, current = [], window.start
    while current <= window.end:
        starts.append(current)
        current += _step(window.interval)
    return starts


def bucket_end(window: ViewWindow, start: datetime) -> datetime:
    return start + _step(window.interval)
