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

"""Which git product a git setting is: its stored `provider`, else the URL rule."""

from __future__ import annotations

from codemie.core.models import CodeRepoType
from codemie.rest_api.models.settings import GitProvider, Settings


def git_provider(setting: Settings) -> CodeRepoType:
    """Which git product a setting is: its stored `provider`, else the URL rule. One accessor for every reader."""
    stored = setting.credential("provider") if setting.credential_values else None
    if stored:
        try:
            return CodeRepoType(GitProvider(stored).value)
        except ValueError:
            return CodeRepoType.UNKNOWN
    return CodeRepoType.from_link(setting.credential("url") or "")
