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

from sqlalchemy import ColumnElement, Text, column, literal_column, table
from sqlalchemy.dialects.postgresql import JSONB, UUID

LEGACY_LITERAL_NAME = re.compile(r"[A-Za-z_]\w*", re.ASCII)


class NotALegacyLiteralError(ValueError):
    pass


def legacy_literal(value: str) -> ColumnElement[str]:
    if not LEGACY_LITERAL_NAME.fullmatch(value):
        raise NotALegacyLiteralError(value)
    return literal_column(f"'{value}'", Text)


assistants = table(
    "assistants",
    column("id", Text),
    column("created_by", JSONB),
    column("creator", Text),
    column("project", Text),
)

index_info = table(
    "index_info",
    column("id", Text),
    column("created_by", JSONB),
    column("project_name", Text),
)

workflows = table(
    "workflows",
    column("id", Text),
    column("created_by", JSONB),
    column("project", Text),
)

settings = table(
    "settings",
    column("id", Text),
    column("user_id", Text),
    column("project_name", Text),
    column("setting_type"),
    column("credential_type"),
)

skills = table(
    "skills",
    column("id", Text),
    column("created_by", JSONB),
    column("project", Text),
)

conversations = table(
    "conversations",
    column("id", Text),
    column("user_id", Text),
)

hosted_applications = table(
    "hosted_applications",
    column("id", UUID(as_uuid=False)),
    column("created_by", JSONB),
    column("project", Text),
    column("security_state", Text),
)
