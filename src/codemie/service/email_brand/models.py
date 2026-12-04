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


"""Validated, vendor-neutral brand model for platform emails."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

TOKEN_RE = re.compile(r"\{(\w+)\}")


class BrandConfigError(Exception):
    """Raised when brand.yaml is invalid; the message starts with the dotted field path."""


@dataclass(frozen=True)
class LogoImage:
    file_name: str
    mime: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class EmailBrand:
    product_name: str
    sender_name: str
    signature: str
    palette: dict[str, str]
    logo: LogoImage | None
    messages: dict[str, dict[str, str]]
    sender_name_explicit: bool = False


def substitute_tokens(text: str, values: Mapping[str, str | None]) -> str:
    """Replace ``{name}`` tokens by regex. Unsupplied tokens become an empty string."""
    return TOKEN_RE.sub(lambda m: str(values.get(m.group(1)) or ""), text)
