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

import re
from pathlib import Path

from codemie_acs.service.registry.event_types import EVENT_TYPES, WRITE_EVENT_TYPES

REPO_ROOT = Path(__file__).resolve().parents[2]
SQL_SOURCES = REPO_ROOT / "src" / "codemie_acs" / "repository" / "sql"
WRITE_EVENT_SOURCE = SQL_SOURCES / "040_acs_write_event.sql"
QUOTED_NAME = re.compile(r"'([a-z_]+\.[a-z_]+)'")
SETTING_PREFIX = "acs."


def event_type_literals(sql: str) -> set[str]:
    return {name for name in QUOTED_NAME.findall(sql) if not name.startswith(SETTING_PREFIX)}


def test_sql_sources_write_only_registered_event_types() -> None:
    sources = sorted(SQL_SOURCES.glob("*.sql"))
    assert sources
    unregistered = {
        source.name: sorted(event_type_literals(source.read_text(encoding="utf-8")) - EVENT_TYPES) for source in sources
    }

    assert {name: types for name, types in unregistered.items() if types} == {}


def test_write_event_accepts_exactly_the_registered_write_types() -> None:
    assert event_type_literals(WRITE_EVENT_SOURCE.read_text(encoding="utf-8")) == WRITE_EVENT_TYPES
