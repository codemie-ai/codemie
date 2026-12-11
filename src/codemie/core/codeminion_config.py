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

"""The CodeMinion configuration an assistant of type ``codeminion`` carries, versioned with it."""

from __future__ import annotations

import re
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from codemie.configs.public_hosts import GROUP_ID_PATTERN
from codemie.core.text_redaction import has_userinfo
from codemie.core.codeminion_repository_entry import check_repository_entry


class CodeMinionRepository(BaseModel):
    url: str
    branch: str | None = None
    name: str | None = None


_MARKETPLACE_PATTERN = re.compile(r"https?://[A-Za-z0-9.-]+(:\d+)?/[A-Za-z0-9._~/-]+")
_PLUGIN_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class CodeMinionPlugin(BaseModel):
    """A Claude Code plugin to install from a marketplace; patterns are enforced by ``CodeMinionConfig``."""

    model_config = ConfigDict(extra="forbid")

    marketplace: str
    plugin: str


GroupId = Annotated[str, StringConstraints(pattern=GROUP_ID_PATTERN)]


class CodeMinionPublicHosts(BaseModel):
    """The public host group ids (customer config ``public_host_groups``) a CodeMinion may read in each phase.

    Ids the config does not hold (any more) are kept as given: the gateway resolves them to no host, and the form
    shows them as unavailable.
    """

    model_config = ConfigDict(extra="forbid")

    setup: list[GroupId] = Field(default_factory=list, max_length=20)
    work: list[GroupId] = Field(default_factory=list, max_length=20)


class CodeMinionConfig(BaseModel):
    """Configuration of a CodeMinion assistant; ``setup_integrations`` None means "same as integrations"."""

    agent: Literal["claude-code"] = "claude-code"
    repositories: list[CodeMinionRepository] = Field(default_factory=list, max_length=20)
    plugins: list[CodeMinionPlugin] = Field(default_factory=list, max_length=20)
    integrations: list[str] = Field(default_factory=list, max_length=20)
    setup_integrations: list[str] | None = Field(default=None, max_length=20)
    setup_script: str | None = None
    public_hosts: CodeMinionPublicHosts = Field(default_factory=CodeMinionPublicHosts)

    @model_validator(mode="after")
    def _check_repositories(self) -> Self:
        for index, repository in enumerate(self.repositories):
            if repository.name is None:
                repository.name = _repository_name(repository.url)
            entry = repository.model_dump(exclude_none=True)
            problem = check_repository_entry(entry, index, strict=True)
            if problem is not None:
                # The message names the position and field only; the URL may hold a secret.
                raise ValueError(f"codeminion.repositories[{index}].{problem.split(': ', 1)[1]}")
        return self

    @model_validator(mode="after")
    def _check_plugins(self) -> Self:
        for index, entry in enumerate(self.plugins):
            for field, pattern in (("marketplace", _MARKETPLACE_PATTERN), ("plugin", _PLUGIN_PATTERN)):
                value = getattr(entry, field)
                if not pattern.fullmatch(value) or has_userinfo(value):
                    # The message names the position and field only, never the value.
                    raise ValueError(f"codeminion.plugins[{index}].{field} is not allowed")
        return self


def _repository_name(url: str) -> str:
    """Last URL segment without a trailing ``.git``; empty when there is none."""
    segment = url.rstrip("/").rsplit("/", 1)[-1]
    return segment.removesuffix(".git")
