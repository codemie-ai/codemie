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

"""The loop guard (AC8): blocking DB checkouts and token sealing/opening that a CodeMinions coroutine makes on the
event loop are recorded, then fail; a test body's own setup on the loop is not the rule's business."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import QueuePool

from codemie.service.codeminions.channel import tokens
from tests.codemie.service.codeminions.loop_guard import SVC_ROOT, watch_loop

pytestmark = pytest.mark.asyncio


class _ReversingKms:
    def encrypt(self, data):
        return "enc:" + data[::-1]

    def decrypt(self, data):
        return data.removeprefix("enc:")[::-1]


@pytest.fixture
def kms(monkeypatch):
    monkeypatch.setattr(
        tokens, "EncryptionFactory", SimpleNamespace(get_current_encryption_service=lambda: _ReversingKms())
    )
    tokens.clear_cache()
    yield
    tokens.clear_cache()


@pytest.fixture
def file_engine(tmp_path):
    """The shape of the CodeMinions test engines: a file sqlite (``QueuePool``)."""
    engine = create_engine(f"sqlite:///{tmp_path / 'guard.db'}", connect_args={"check_same_thread": False})
    yield engine
    engine.dispose()


@pytest.fixture
def renew_shaped_engine(tmp_path):
    """The renew engine's pool shape (``owner.renew_engine``): one connection, no overflow."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'renew.db'}",
        connect_args={"check_same_thread": False},
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
    )
    yield engine
    engine.dispose()


def _select_one(engine) -> None:
    with engine.connect() as connection:
        connection.execute(text("select 1"))


# Stand-ins for service coroutines, compiled under a root of their own so the deliberate hits below are watched only
# by the guard each test opens, never by the autouse one (whose root is the real service tree).
STAND_IN_ROOT = "/stand-in/codeminions/"
_STAND_IN_SOURCE = """
import asyncio

async def checkout_directly(engine):
    select_one(engine)

async def checkout_through_a_helper(engine):
    helper(engine)

async def checkout_off_the_loop(engine):
    await asyncio.to_thread(select_one, engine)

async def seal_and_open(tokens):
    sealed = tokens.seal("tok")
    return [tokens.open_token(sealed), tokens.open_token(sealed)]

async def seal_and_open_off_the_loop(tokens):
    sealed = await asyncio.to_thread(tokens.seal, "tok")
    return await asyncio.to_thread(tokens.open_token, sealed)

async def checkout_then_swallow(engine):
    try:
        select_one(engine)
        raise RuntimeError("the handler logs and retries")
    except RuntimeError:
        pass

async def checkout_in_an_async_generator(engine):
    select_one(engine)
    yield

async def await_a_collaborator(collaborator, engine):
    await collaborator(engine)
"""
_ELSEWHERE_SOURCE = """
async def production_coroutine_outside_the_tree(engine):
    select_one(engine)
"""


def _helper(engine) -> None:
    _select_one(engine)


_stand_in_globals = {"select_one": _select_one, "helper": _helper}
exec(compile(_STAND_IN_SOURCE, f"{STAND_IN_ROOT}stand_in.py", "exec"), _stand_in_globals)  # noqa: S102
svc = SimpleNamespace(**_stand_in_globals)
_elsewhere_globals = {"select_one": _select_one}
exec(compile(_ELSEWHERE_SOURCE, "/stand-in/elsewhere/other.py", "exec"), _elsewhere_globals)  # noqa: S102
elsewhere = SimpleNamespace(**_elsewhere_globals)


async def _async_test_double(engine) -> None:
    """A fake port method: test code that reads the DB on the loop to assert ordering."""
    _select_one(engine)


def _watch():
    return watch_loop(roots=(STAND_IN_ROOT,))


async def test_the_default_root_is_the_codeminions_service_tree():
    assert SVC_ROOT.endswith("/src/codemie/service/codeminions/")
    assert (Path(SVC_ROOT) / "sessions" / "service.py").is_file()


async def test_a_service_coroutines_checkout_on_the_loop_is_recorded_with_its_stack(file_engine):
    with _watch() as guard:
        await svc.checkout_directly(file_engine)
    assert [hit.what for hit in guard.hits] == ["pool checkout"]
    assert "_select_one" in guard.hits[0].stack


async def test_a_checkout_through_a_sync_helper_of_a_service_coroutine_is_recorded(file_engine):
    with _watch() as guard:
        await svc.checkout_through_a_helper(file_engine)
    assert [hit.what for hit in guard.hits] == ["pool checkout"]


async def test_a_service_async_generators_checkout_is_recorded(file_engine):
    with _watch() as guard:
        async for _ in svc.checkout_in_an_async_generator(file_engine):
            pass
    assert [hit.what for hit in guard.hits] == ["pool checkout"]


async def test_a_service_coroutines_checkout_through_to_thread_is_not_recorded(file_engine):
    with _watch() as guard:
        await svc.checkout_off_the_loop(file_engine)
    assert guard.hits == []


async def test_a_test_bodys_own_checkout_on_the_loop_is_not_recorded(file_engine):
    with _watch() as guard:
        _select_one(file_engine)
    assert guard.hits == []


async def test_the_renew_engines_one_connection_pool_is_watched_too(renew_shaped_engine):
    with _watch() as guard:
        await svc.checkout_directly(renew_shaped_engine)
        await svc.checkout_off_the_loop(renew_shaped_engine)
    assert [hit.what for hit in guard.hits] == ["pool checkout"]


async def test_an_async_test_double_awaited_by_a_service_coroutine_is_not_recorded(file_engine):
    with _watch() as guard:
        await svc.await_a_collaborator(_async_test_double, file_engine)
    assert guard.hits == []


async def test_a_production_coroutine_outside_the_tree_passes_the_hit_to_its_service_caller(file_engine):
    with _watch() as guard:
        await svc.await_a_collaborator(elsewhere.production_coroutine_outside_the_tree, file_engine)
        await elsewhere.production_coroutine_outside_the_tree(file_engine)  # no service caller: not the rule's
    assert [hit.what for hit in guard.hits] == ["pool checkout"]


def test_a_checkout_outside_any_loop_is_not_recorded(file_engine):
    with _watch() as guard:
        _select_one(file_engine)
    assert guard.hits == []


async def test_a_service_coroutines_seal_and_open_token_on_the_loop_are_recorded(kms):
    with _watch() as guard:
        assert await svc.seal_and_open(tokens) == ["tok", "tok"]  # a cache hit is still a blocking call site
    assert [hit.what for hit in guard.hits] == ["tokens.seal", "tokens.open_token", "tokens.open_token"]


async def test_a_service_coroutines_seal_and_open_token_off_the_loop_are_not_recorded(kms):
    with _watch() as guard:
        assert await svc.seal_and_open_off_the_loop(tokens) == "tok"
    assert guard.hits == []


async def test_a_hit_swallowed_by_the_service_still_fails_at_teardown(file_engine):
    with _watch() as guard:
        await svc.checkout_then_swallow(file_engine)
    with pytest.raises(pytest.fail.Exception) as failure:
        guard.assert_clean()
    assert "pool checkout" in failure.value.msg
    assert "_select_one" in failure.value.msg


async def test_a_clean_run_passes_at_teardown(file_engine):
    with _watch() as guard:
        await svc.checkout_off_the_loop(file_engine)
    guard.assert_clean()


async def test_nothing_is_watched_after_the_guard_exits(file_engine, kms):
    original_seal = tokens.seal
    with _watch() as guard:
        assert tokens.seal is not original_seal
    assert tokens.seal is original_seal
    await svc.checkout_directly(file_engine)
    tokens.seal("tok")
    assert guard.hits == []


async def test_the_autouse_fixture_yields_the_recorder(loop_guard, file_engine):
    await svc.checkout_off_the_loop(file_engine)
    assert loop_guard.hits == []
