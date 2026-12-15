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

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from codemie.repository.user_repository import user_repository
from codemie.service.user.creator_names import (
    creator_ids_to_resolve,
    lookup_creator_names,
    resolve_creator_names,
)

ALICE_ID = str(uuid4())
BOB_ID = str(uuid4())


def _user(name: str | None, username: str):
    return SimpleNamespace(name=name, username=username)


def _async_session_cm():
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=MagicMock(name="async_session"))
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


def test_creator_ids_to_resolve_drops_none_empty_and_system():
    assert creator_ids_to_resolve([None, "", "system", ALICE_ID, ALICE_ID]) == {ALICE_ID}


def test_creator_ids_to_resolve_empty_input_gives_empty_set():
    assert creator_ids_to_resolve([None, "", "system"]) == set()


@pytest.mark.asyncio
async def test_resolve_creator_names_makes_one_batched_lookup_and_falls_back_to_username():
    session = MagicMock()
    users = {ALICE_ID: _user("Alice Smith", "alice"), BOB_ID: _user(None, "bob")}
    with patch.object(user_repository, "aget_users_by_ids", AsyncMock(return_value=users)) as lookup:
        names = await resolve_creator_names(session, [ALICE_ID, BOB_ID, "system", None])

    lookup.assert_awaited_once_with(session, {ALICE_ID, BOB_ID})
    assert names == {ALICE_ID: "Alice Smith", BOB_ID: "bob"}


@pytest.mark.asyncio
async def test_resolve_creator_names_omits_users_without_any_name():
    session = MagicMock()
    with patch.object(user_repository, "aget_users_by_ids", AsyncMock(return_value={ALICE_ID: _user("", "")})):
        names = await resolve_creator_names(session, [ALICE_ID])

    assert names == {}


@pytest.mark.asyncio
async def test_resolve_creator_names_skips_lookup_when_nothing_to_resolve():
    session = MagicMock()
    with patch.object(user_repository, "aget_users_by_ids", AsyncMock()) as lookup:
        names = await resolve_creator_names(session, ["system", "", None])

    lookup.assert_not_awaited()
    assert names == {}


@pytest.mark.asyncio
async def test_resolve_creator_names_propagates_lookup_errors_to_the_caller_session():
    """Budgets relies on this: the error reaches the caller instead of being swallowed on its session."""
    session = MagicMock()
    with patch.object(user_repository, "aget_users_by_ids", AsyncMock(side_effect=RuntimeError("db down"))):
        with pytest.raises(RuntimeError, match="db down"):
            await resolve_creator_names(session, [ALICE_ID])


@pytest.mark.asyncio
async def test_lookup_creator_names_degrades_to_empty_map_when_resolution_raises():
    with (
        patch("codemie.service.user.creator_names.get_async_session", return_value=_async_session_cm()),
        patch.object(user_repository, "aget_users_by_ids", AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        names = await lookup_creator_names([ALICE_ID])

    assert names == {}


@pytest.mark.asyncio
async def test_resolve_creator_names_keeps_deactivated_users_and_username_fallback():
    """Settled rule: only soft-deleted users are filtered by the repository. Deactivated users resolve, and an
    email-form username is shown when the display name is empty."""
    session = MagicMock()
    users = {ALICE_ID: _user("", "dana@example.com"), BOB_ID: _user("Bob Inactive", "bob")}
    with patch.object(user_repository, "aget_users_by_ids", AsyncMock(return_value=users)):
        names = await resolve_creator_names(session, [ALICE_ID, BOB_ID])

    assert names == {ALICE_ID: "dana@example.com", BOB_ID: "Bob Inactive"}


@pytest.mark.asyncio
async def test_non_uuid_creator_is_never_resolved_to_a_name():
    """Emails and other non-UUID values are dropped by the repository, so no name and no SQL is produced."""
    session = MagicMock()
    session.execute = AsyncMock()
    names = await resolve_creator_names(session, ["alice@example.com", "not-a-uuid"])

    session.execute.assert_not_awaited()
    assert names == {}


LOCAL_ID = "local-dev-user"


@pytest.mark.asyncio
async def test_exact_ids_resolves_name_and_falls_back_to_username_in_one_batch():
    session = MagicMock()
    users = {LOCAL_ID: _user("Local Developer", "devuser"), ALICE_ID: _user(None, "alice")}
    with (
        patch.object(user_repository, "aget_users_by_exact_ids", AsyncMock(return_value=users)) as exact,
        patch.object(user_repository, "aget_users_by_ids", AsyncMock()) as uuid_only,
    ):
        names = await resolve_creator_names(session, [LOCAL_ID, ALICE_ID, "system", None], exact_ids=True)

    exact.assert_awaited_once_with(session, {LOCAL_ID, ALICE_ID})
    uuid_only.assert_not_awaited()
    assert names == {LOCAL_ID: "Local Developer", ALICE_ID: "alice"}


@pytest.mark.asyncio
async def test_exact_ids_omits_soft_deleted_ids_the_repository_did_not_return():
    session = MagicMock()
    with patch.object(user_repository, "aget_users_by_exact_ids", AsyncMock(return_value={})):
        names = await resolve_creator_names(session, ["deleted-local-user"], exact_ids=True)

    assert names == {}


@pytest.mark.asyncio
async def test_exact_ids_never_falls_back_to_the_raw_id_for_an_unknown_creator():
    session = MagicMock()
    with patch.object(user_repository, "aget_users_by_exact_ids", AsyncMock(return_value={})):
        names = await resolve_creator_names(session, ["dana@example.com"], exact_ids=True)

    assert "dana@example.com" not in names
    assert names == {}


@pytest.mark.asyncio
async def test_default_mode_never_uses_the_exact_lookup_for_non_uuid_ids():
    """Budgets keeps the UUID-only path: non-UUID ids must not reach the exact-match method."""
    session = MagicMock()
    with (
        patch.object(user_repository, "aget_users_by_exact_ids", AsyncMock()) as exact,
        patch.object(user_repository, "aget_users_by_ids", AsyncMock(return_value={})),
    ):
        names = await resolve_creator_names(session, [LOCAL_ID])

    exact.assert_not_awaited()
    assert names == {}


@pytest.mark.asyncio
async def test_exact_ids_propagates_lookup_errors_to_the_caller_session():
    session = MagicMock()
    with patch.object(user_repository, "aget_users_by_exact_ids", AsyncMock(side_effect=RuntimeError("db down"))):
        with pytest.raises(RuntimeError, match="db down"):
            await resolve_creator_names(session, [LOCAL_ID], exact_ids=True)


@pytest.mark.asyncio
async def test_lookup_creator_names_exact_mode_degrades_to_empty_map_when_resolution_raises():
    with (
        patch("codemie.service.user.creator_names.get_async_session", return_value=_async_session_cm()),
        patch.object(user_repository, "aget_users_by_exact_ids", AsyncMock(side_effect=RuntimeError("db down"))),
    ):
        names = await lookup_creator_names([LOCAL_ID], exact_ids=True)

    assert names == {}


@pytest.mark.asyncio
async def test_lookup_creator_names_exact_mode_uses_one_session_and_one_batch():
    with (
        patch("codemie.service.user.creator_names.get_async_session", return_value=_async_session_cm()) as open_session,
        patch.object(
            user_repository,
            "aget_users_by_exact_ids",
            AsyncMock(return_value={LOCAL_ID: _user("Local Developer", "devuser")}),
        ) as exact,
    ):
        names = await lookup_creator_names([LOCAL_ID, ALICE_ID, LOCAL_ID], exact_ids=True)

    open_session.assert_called_once()
    exact.assert_awaited_once()
    assert exact.await_args.args[1] == {LOCAL_ID, ALICE_ID}
    assert names == {LOCAL_ID: "Local Developer"}


@pytest.mark.asyncio
async def test_lookup_creator_names_opens_no_session_when_nothing_to_resolve():
    with patch("codemie.service.user.creator_names.get_async_session") as open_session:
        names = await lookup_creator_names(["system", None, ""])

    open_session.assert_not_called()
    assert names == {}


@pytest.mark.asyncio
async def test_lookup_creator_names_degrades_when_session_cannot_be_opened():
    with patch("codemie.service.user.creator_names.get_async_session", side_effect=RuntimeError("no pool")):
        names = await lookup_creator_names([ALICE_ID])

    assert names == {}


@pytest.mark.asyncio
async def test_lookup_creator_names_warning_logs_error_type_and_id_count_only():
    """The raw exception message can carry SQL text and bound ids, so only its class name is logged."""
    with (
        patch("codemie.service.user.creator_names.get_async_session", return_value=_async_session_cm()),
        patch.object(
            user_repository,
            "aget_users_by_ids",
            AsyncMock(side_effect=RuntimeError("SELECT leaked 'alice@example.com'")),
        ),
        patch("codemie.service.user.creator_names.logger") as logger,
    ):
        names = await lookup_creator_names([ALICE_ID, BOB_ID])

    assert names == {}
    logger.warning.assert_called_once_with("creator_names_lookup_failed: id_count=2, error_type=RuntimeError")
