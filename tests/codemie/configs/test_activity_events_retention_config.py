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

import pytest
from pydantic import ValidationError

from codemie.configs.config import Config


def test_activity_events_defaults_match_spec():
    c = Config(_env_file=None)
    assert c.ACTIVITY_EVENTS_ENABLED is True
    assert c.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN == {
        "budget_management": 2555,
        "user_management": 2555,
        "project_management": 2555,
    }
    assert c.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE == {"user.login": 90, "user.logout": 90}


def test_rejects_unknown_domain_key():
    with pytest.raises(ValidationError):
        Config(_env_file=None, ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN={"not_a_domain": 10})


def test_rejects_unknown_event_type_key():
    with pytest.raises(ValidationError):
        Config(_env_file=None, ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE={"not.an.event": 10})


def test_rejects_negative_value_in_either_map():
    with pytest.raises(ValidationError):
        Config(_env_file=None, ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN={"budget_management": -1})


def test_zero_is_a_valid_keep_forever_entry():
    c = Config(_env_file=None, ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE={"user.login": 0})
    assert c.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE["user.login"] == 0


def test_empty_json_object_in_env_disables_both_maps(monkeypatch):
    """The documented way to keep everything: the default at 0 and both maps set to {}."""
    monkeypatch.setenv("ACTIVITY_EVENTS_RETENTION_DAYS", "0")
    monkeypatch.setenv("ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN", "{}")
    monkeypatch.setenv("ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE", "{}")

    c = Config(_env_file=None)

    assert c.ACTIVITY_EVENTS_RETENTION_DAYS == 0
    assert c.ACTIVITY_EVENTS_RETENTION_DAYS_BY_DOMAIN == {}
    assert c.ACTIVITY_EVENTS_RETENTION_DAYS_BY_EVENT_TYPE == {}
