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

"""Create-time validation of ``configuration.repositories`` and ``configuration.setup`` (slice 4h, AC4).

The runtime clones each repository and runs the setup script, so a value that could be read as a git option, carry
credentials or escape its directory is refused before any row, binding or sandbox exists. A message names the
repository index and the field only, never the value: a refused URL may hold a secret. Repository auth comes from the
session's git integration (resolved by the sandbox gateway), not the URL, so an scp/SSH URL with a user is
refused by design.
"""

from __future__ import annotations

from typing import Any

from codemie.core.codeminion_repository_entry import check_repository_entry
from codemie.service.codeminions.sessions.errors import InvalidStartSetup


def validate_start_setup(configuration: dict[str, Any] | None) -> None:
    """Raise :class:`InvalidStartSetup` when ``repositories`` or ``setup`` cannot be sent; null or absent is fine."""
    if not configuration:
        return
    repositories = configuration.get("repositories")
    if repositories is not None:
        if not isinstance(repositories, list):
            raise InvalidStartSetup("repositories: must be a list")
        for index, entry in enumerate(repositories):
            problem = check_repository_entry(entry, index)
            if problem is not None:
                raise InvalidStartSetup(problem)
    setup = configuration.get("setup")
    if setup is not None and not isinstance(setup, str):
        raise InvalidStartSetup("setup: must be a string")
