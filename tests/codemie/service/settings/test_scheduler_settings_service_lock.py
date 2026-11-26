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

"""Tests for the per-datasource advisory lock of SchedulerSettingsService."""

from contextlib import nullcontext
from unittest.mock import MagicMock, patch

from codemie.service.settings import scheduler_settings_service as svc


def test_schedule_lock_uses_dedicated_engine_with_bounded_wait():
    """Lock waiters must not draw from the shared pool the lock holder needs, and must not wait forever."""
    session = MagicMock()
    session.begin.return_value = nullcontext()
    session_cls = MagicMock()
    session_cls.return_value.__enter__.return_value = session
    lock_engine = object()

    with (
        patch.object(svc, "_get_lock_engine", return_value=lock_engine),
        patch.object(svc.Settings, "get_engine", side_effect=AssertionError("shared pool must not be used")),
        patch.object(svc, "Session", session_cls),
        svc._datasource_schedule_lock("ds-1"),
    ):
        pass

    session_cls.assert_called_once_with(lock_engine)
    statements = [str(c.args[0]) for c in session.execute.call_args_list]
    assert "lock_timeout" in statements[0]
    assert "pg_advisory_xact_lock" in statements[1]
