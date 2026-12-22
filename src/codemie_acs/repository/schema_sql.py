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

"""Puts the configured database schema into the text of an ACS SQL source.

An ACS SQL source names its schema with ``@@SCHEMA@@`` and so does the copy of it in a migration. Rendering replaces
the placeholder, so the stored text of each object carries the schema of the deployment and does not depend on the
search path of the session that runs it.
"""

from __future__ import annotations

import re

from codemie.configs import config

SCHEMA_PLACEHOLDER = "@@SCHEMA@@"
SCHEMA_NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def _checked(schema: str, origin: str) -> str:
    if not SCHEMA_NAME.fullmatch(schema):
        raise ValueError(
            f"{origin} {schema!r} is not a plain lowercase schema name "
            "(letters, digits and underscores, at most 63 characters, not starting with a digit)"
        )
    return schema


def configured_schema() -> str:
    return _checked(config.DEFAULT_DB_SCHEMA, "DEFAULT_DB_SCHEMA")


def render(sql: str, schema: str | None = None) -> str:
    name = configured_schema() if schema is None else _checked(schema, "the schema")
    return sql.replace(SCHEMA_PLACEHOLDER, name)
