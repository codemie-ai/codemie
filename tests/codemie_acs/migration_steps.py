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

import importlib
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

from alembic.config import Config

from codemie.clients.postgres import PostgresClient
from codemie.configs import config

VERSIONS_DIR = Path(__file__).resolve().parents[2] / "src" / "external" / "alembic" / "versions"


def alembic_config() -> Config:
    cfg = Config(config.ALEMBIC_INI_PATH)
    cfg.set_main_option("script_location", str(config.ALEMBIC_MIGRATIONS_DIR))
    return cfg


def migration_path(name: str) -> Path:
    matches = list(VERSIONS_DIR.glob(f"*_{name}.py"))
    assert len(matches) == 1, f"expected one {name} migration, found {matches}"
    return matches[0]


def migration_module(name: str) -> ModuleType:
    return importlib.import_module(f"external.alembic.versions.{migration_path(name).stem}")


def migrate(action: Callable[[Config, str], None], revision: str) -> None:
    PostgresClient.cleanup_engine()
    action(alembic_config(), revision)
    PostgresClient.cleanup_engine()
