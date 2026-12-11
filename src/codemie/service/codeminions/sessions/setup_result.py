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

"""A failed setup's result made safe for the backend log (slice 4h, AC11).

The result is host output: the setup script may echo URLs with credentials and may print control characters that
would forge log lines. Control characters become spaces, then ``redact_text`` removes URL userinfo, masks query
values and masks token shapes, and only then is the text cut to 200 characters.
"""

from __future__ import annotations

from codemie.core.text_redaction import redact_text

_CONTROL_TO_SPACE = dict.fromkeys((*range(32), 127), " ")
_SETUP_RESULT_LOG_LIMIT = 200


def bounded_setup_result(result: str | None) -> str:
    """A failed setup's result for the log: control characters as spaces, URL userinfo removed, query values and
    tokens masked, cut to 200."""
    text = redact_text((result or "").translate(_CONTROL_TO_SPACE))
    return text[:_SETUP_RESULT_LOG_LIMIT]
