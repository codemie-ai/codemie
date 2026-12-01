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

from typing import Any

from codemie.core.exceptions import ValidationException

MAX_MCP_CONFIG_IDS = 400
# Matches no link row: a real catalogue id is never empty. A non-empty list keeps every caller's
# ``if not ids`` / truthiness check on the "filter is active" side.
MATCH_NOTHING_MCP_CONFIG_IDS = [""]
INVALID_MCP_CONFIG_IDS_MESSAGE = "Invalid mcp_config_ids format: mcp_config_ids must be a list of strings"


def normalize_mcp_config_ids(value: Any) -> list[str] | None:
    """
    Validate and normalize the optional ``mcp_config_ids`` filter.

    - None, "" or an empty list -> None: no filter (the UI sends ``[]`` when nothing is selected).
    - A non-empty list (or non-empty string) whose items are all blank, e.g. ``[" "]`` -> ``[""]``: a filter
      that matches nothing. A value was given, it just names no id.
    - A bare string is one id: ``"a"`` -> ``["a"]``.
    - A list is stripped, blanks dropped, duplicates removed (order kept).
    - Unknown ids are kept and simply match nothing - callers must not check them for existence.

    Raises:
        ValidationException: if the value is neither a string nor a list, a list item is not a string,
            or more than 400 distinct ids are given.
    """
    if value is None or value == "":
        return None

    if isinstance(value, str):
        value = [value]

    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValidationException(INVALID_MCP_CONFIG_IDS_MESSAGE)

    ids = list(dict.fromkeys(v.strip() for v in value if v.strip()))
    if len(ids) > MAX_MCP_CONFIG_IDS:
        raise ValidationException(f"Invalid mcp_config_ids format: at most {MAX_MCP_CONFIG_IDS} ids are allowed")

    if ids:
        return ids
    # Empty list: no filter. Non-empty but all blank: a filter value that matches nothing.
    return list(MATCH_NOTHING_MCP_CONFIG_IDS) if value else None
