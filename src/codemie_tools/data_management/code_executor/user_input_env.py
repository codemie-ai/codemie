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

"""USER_INPUT delivery for workflow code executor states: sanitizing and bounding the end user's prompt."""

from __future__ import annotations

from langchain_core.tools import ToolException

USER_INPUT_MAX_BYTES = 32768
_SURROGATE_MIN = 0xD800
_SURROGATE_MAX = 0xDFFF


def build_user_input_env(user_input: str | None) -> dict[str, str] | None:
    """The USER_INPUT env of one call, or None when the workflow state did not ask for it.

    Error messages never carry the value: it is the end user's prompt.
    """
    if user_input is None:
        return None
    text = str(user_input).replace("\x00", "")
    text = "".join(ch for ch in text if not _SURROGATE_MIN <= ord(ch) <= _SURROGATE_MAX)
    size = len(text.encode("utf-8"))
    if size > USER_INPUT_MAX_BYTES:
        raise ToolException(f"User input is {size} bytes, which exceeds the {USER_INPUT_MAX_BYTES} byte limit.")
    return {"USER_INPUT": text}
