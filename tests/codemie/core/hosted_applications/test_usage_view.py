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

"""The two views of the Usage tab: their UTC windows and bucket axes."""

from datetime import datetime, timedelta, timezone

from codemie.core.hosted_applications.usage_view import ViewWindow, bucket_end, bucket_starts, view_window

NOW = datetime(2026, 11, 18, 12, tzinfo=timezone.utc)  # a Wednesday


def day(month, number):
    return datetime(2026, month, number, tzinfo=timezone.utc)


def test_daily_window_is_30_calendar_days_ending_today():
    window = view_window("daily_30d", NOW)

    assert (window.interval, window.start, window.end) == ("day", day(10, 20), NOW)
    starts = bucket_starts(window)
    assert len(starts) == 30 and starts[0] == day(10, 20) and starts[-1] == day(11, 18)


def test_weekly_window_starts_on_the_monday_of_the_week_182_days_back():
    window = view_window("weekly_6m", NOW)

    assert (window.interval, window.start) == ("week", day(5, 18))
    starts = bucket_starts(window)
    assert starts[0] == day(5, 18) and starts[-1] == day(11, 16)
    assert {start.weekday() for start in starts} == {0}
    assert all(later - earlier == timedelta(days=7) for earlier, later in zip(starts, starts[1:]))


def test_bucket_end_is_one_day_or_one_week_after_the_start():
    daily = view_window("daily_30d", NOW)
    weekly = view_window("weekly_6m", NOW)

    assert bucket_end(daily, day(11, 1)) == day(11, 2)
    assert bucket_end(weekly, day(11, 2)) == day(11, 9)
    assert isinstance(daily, ViewWindow)
