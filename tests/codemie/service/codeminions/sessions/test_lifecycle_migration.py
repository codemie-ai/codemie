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

"""Lifecycle migration: the four session columns, the activity index and the two deadline settings."""

from __future__ import annotations

from codemie.configs.config import Config as AppConfig
from codemie.rest_api.models.codeminions import SESSION_EVENT_TURN_KINDS_INDEX_NAME, CodeMinionsSession

LIFECYCLE_COLUMNS = ("failure_reason", "recovery_snapshot_time", "recovered_at", "resuming_since")


def test_model_has_lifecycle_columns():
    columns = CodeMinionsSession.__table__.columns
    for name in LIFECYCLE_COLUMNS:
        assert name in columns
        assert columns[name].nullable is True


def test_activity_index_covers_the_idle_kinds():
    from codemie.rest_api.models.codeminions import CodeMinionsSessionEvent

    names = {index.name for index in CodeMinionsSessionEvent.__table__.indexes}
    assert SESSION_EVENT_TURN_KINDS_INDEX_NAME in names
    assert "ix_codeminions_session_events_activity_kinds" in names


def test_deadline_settings_defaults():
    fields = AppConfig.model_fields
    assert fields["CODEMINIONS_IDLE_S"].default == 900
    assert fields["CODEMINIONS_RESUME_DEADLINE_S"].default == 900
