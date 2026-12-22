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

from __future__ import annotations

from dataclasses import dataclass, field

from tests.codemie_acs.seed import ALPHA, BETA, CASE_GRANTEE

READ = "read"
WRITE = "write"
DELETE = "delete"
ALL_ABILITIES = [READ, WRITE, DELETE]
PERSONAL = "personal:"


@dataclass(frozen=True)
class DetailCase:
    user: str
    assistant: str
    verdict: bool
    user_abilities: list[str]
    legacy_status: int
    via_login: bool = False

    @property
    def id(self) -> str:
        return f"{self.user}-on-{self.assistant}"


@dataclass(frozen=True)
class ListCase:
    name: str
    user: str
    assistants: frozenset[str]
    total: int
    scope: str | None = None
    project: str | tuple[str, ...] | None = None
    per_page: int = 100
    pages: int = 1
    abilities: dict[str, list[str]] = field(default_factory=dict)

    @property
    def id(self) -> str:
        return self.name


DETAIL_CASES: tuple[DetailCase, ...] = (
    DetailCase("O", "P", True, ALL_ABILITIES, 200),
    DetailCase("PA", "P", True, ALL_ABILITIES, 200),
    DetailCase("AD", "P", True, ALL_ABILITIES, 200),
    DetailCase("G", "P", True, [READ], 200),
    DetailCase("G", "W", True, [READ], 200),
    DetailCase("G", "K", True, [READ], 200),
    DetailCase("G", "GL", True, [READ], 200),
    DetailCase("X", "GL", True, [READ], 200),
    DetailCase("M", "S", True, [READ], 200),
    DetailCase("R", "P", True, [READ], 200),
    DetailCase("X", "P", False, [], 401),
    DetailCase("M", "P", False, [], 401),
    DetailCase("E", "P", False, [], 401),
    DetailCase("E", "GL", False, [], 401),
    DetailCase("D", "P", False, [], 401, via_login=True),
)

GRANTED_TO_G = frozenset({"P", "S", "W", "K"})
READ_ONLY = {key: [READ] for key in GRANTED_TO_G}

LIST_CASES: tuple[ListCase, ...] = (
    ListCase("G-default", "G", GRANTED_TO_G, 4, abilities=READ_ONLY),
    ListCase("G-default-2-per-page", "G", GRANTED_TO_G, 4, per_page=2, pages=2, abilities=READ_ONLY),
    ListCase("G-scope-all", "G", GRANTED_TO_G | {"GL"}, 5, scope="all", abilities={**READ_ONLY, "GL": [READ]}),
    ListCase("G-project-alpha", "G", GRANTED_TO_G, 4, project=ALPHA, abilities=READ_ONLY),
    ListCase("G-project-beta", "G", frozenset(), 0, pages=0, project=BETA),
    ListCase("G-personal-project", "G", GRANTED_TO_G, 4, project=f"{PERSONAL}G", abilities=READ_ONLY),
    ListCase(
        "G-personal-project-with-marketplace",
        "G",
        GRANTED_TO_G | {"GL"},
        5,
        scope="project_with_marketplace",
        project=f"{PERSONAL}G",
        abilities={**READ_ONLY, "GL": [READ]},
    ),
    ListCase(
        "G-project-list-with-marketplace",
        "G",
        GRANTED_TO_G | {"GL"},
        5,
        scope="project_with_marketplace",
        project=(BETA, f"{PERSONAL}G"),
        abilities={**READ_ONLY, "GL": [READ]},
    ),
    ListCase("E-default", "E", frozenset(), 0, pages=0),
    ListCase("X-default", "X", frozenset(), 0, pages=0),
    ListCase("X-scope-all", "X", frozenset({"GL"}), 1, scope="all", abilities={"GL": [READ]}),
    ListCase("R-default", "R", frozenset({"P"}), 1, abilities={"P": [READ]}),
    ListCase("E-scope-all", "E", frozenset({"GL"}), 1, scope="all", abilities={"GL": []}),
    ListCase(
        "E-project-with-marketplace", "E", frozenset(), 0, pages=0, scope="project_with_marketplace", project=BETA
    ),
    ListCase("O-personal-project", "O", frozenset(), 0, pages=0, project=f"{PERSONAL}O"),
    ListCase(
        "case-differing-email-personal-project",
        CASE_GRANTEE,
        frozenset({"P"}),
        1,
        project=f"{PERSONAL}{CASE_GRANTEE}",
        abilities={"P": [READ]},
    ),
    ListCase(
        "dangling-grant-no-effect",
        "O",
        frozenset({"P", "S", "W", "K"}),
        4,
        abilities={key: ALL_ABILITIES for key in ("P", "S", "W", "K")},
    ),
)
