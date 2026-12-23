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

import ast
import inspect

from sqlalchemy import event

from codemie.clients import postgres
from codemie.clients.postgres import PostgresClient
from codemie.configs import config
from codemie_acs.context_api import forget_audit_settings, install_before_a_write

ENGINE_BUILDERS = {"create_engine": "_create_sync_engine", "create_async_engine": "_create_async_engine"}


def _has_listeners(engine) -> bool:
    target = getattr(engine, "sync_engine", engine)
    return event.contains(target, "begin", forget_audit_settings) and event.contains(
        target, "before_cursor_execute", install_before_a_write
    )


def _engine_factory_callers() -> dict[str, set[str]]:
    callers: dict[str, set[str]] = {name: set() for name in ENGINE_BUILDERS}
    for function in ast.walk(ast.parse(inspect.getsource(postgres))):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in callers:
                callers[node.func.id].add(function.name)
    return callers


def test_every_engine_of_the_postgres_client_has_the_audit_listeners(named_async_engine, hosted_engine, monkeypatch):
    monkeypatch.setattr(config, "SPEND_LEDGER_POOL_SIZE", 1)
    engines = {
        "sync": PostgresClient.get_engine(),
        "dedicated": PostgresClient.create_dedicated_engine(1),
        "async": PostgresClient.get_async_engine(),
        "ledger": PostgresClient.get_ledger_async_engine(),
        "named": named_async_engine,
        "hosted": hosted_engine,
    }

    assert len({id(engine) for engine in engines.values()}) == len(engines)
    assert [name for name, engine in engines.items() if not _has_listeners(engine)] == []


def test_engines_are_created_only_in_the_two_builders_that_add_the_listeners():
    assert _engine_factory_callers() == {factory: {builder} for factory, builder in ENGINE_BUILDERS.items()}
