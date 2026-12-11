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

"""Sandbox names minted by CodeMie: ``cm-<uuid4>``."""

from __future__ import annotations

import re
import uuid

_PREFIX = "cm-"
_NAME_RE = re.compile(r"cm-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def new_name() -> str:
    """Mint a fresh sandbox name (lowercase, hyphenated uuid4)."""
    return f"{_PREFIX}{uuid.uuid4()}"


def is_codemie_name(name: str) -> bool:
    """True only for names of exactly the shape ``new_name()`` produces."""
    return _NAME_RE.fullmatch(name) is not None
