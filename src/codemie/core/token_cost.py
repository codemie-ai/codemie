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

"""Cache-token accounting shared by CodeMie spend and the Langfuse cost callback."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def cache_write_tokens(input_token_details: Mapping[str, Any] | None) -> int:
    """Cache-write tokens from ``usage_metadata["input_token_details"]``.

    ``cache_creation``, else the ephemeral 5m + 1h split: langchain_anthropic's ChatAnthropic reports
    writes under ``ephemeral_5m_input_tokens`` / ``ephemeral_1h_input_tokens`` and sets
    ``cache_creation`` to 0 to avoid double counting. A missing or non-numeric value counts as 0."""

    def _count(key: str) -> int:
        try:
            return int(details.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    details = input_token_details or {}
    return _count("cache_creation") or (_count("ephemeral_5m_input_tokens") + _count("ephemeral_1h_input_tokens"))


def uncached_input_tokens(input_tokens: int, cached_tokens: int, cache_creation_tokens: int) -> int:
    """The uncached prompt part of ``input_tokens``, detected by magnitude.

    Anthropic-native responses (/v1/messages, Bedrock) report ``input_tokens`` as the real prompt only,
    with the cache buckets separate. OpenAI-compatible responses (/chat/completions, /responses) and
    langchain_anthropic report a superset that already includes both cache buckets. When
    ``input_tokens`` is at least ``cached_tokens + cache_creation_tokens`` the extra is the real prompt
    (possibly zero when everything was served from cache); otherwise the value is already pure prompt."""
    if input_tokens >= cached_tokens + cache_creation_tokens:
        return input_tokens - cached_tokens - cache_creation_tokens
    return input_tokens
