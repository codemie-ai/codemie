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

import pytest

from codemie.rest_api.models.assistant import Assistant
from codemie.rest_api.security.user import User
from codemie_acs.api import AcsMode, PageRow, page_user_abilities
from codemie_acs.service import facade
from codemie_acs.testing import AcsSeam, acs_seam, seam_list_access

MODES = (AcsMode.LEGACY, AcsMode.SHADOW, AcsMode.ACTIVATING, AcsMode.ENFORCE)


def _user() -> User:
    return User(id="u1", username="u1", name="U One")


def test_default_seam_allows_and_stays_legacy() -> None:
    seam = facade.active_seam

    assert seam is not None
    assert seam.verdict is True
    assert seam.verbs is None
    assert seam.mode == AcsMode.LEGACY
    assert seam.after_revert is False


def test_seam_is_active_inside_and_restored_after() -> None:
    before = facade.active_seam

    with acs_seam(verdict=False, mode=AcsMode.ENFORCE) as seam:
        assert facade.active_seam is seam
        assert seam.verdict is False
        assert seam.mode == AcsMode.ENFORCE

    assert facade.active_seam is before


def test_seam_is_restored_after_exception() -> None:
    before = facade.active_seam

    with pytest.raises(RuntimeError):
        with acs_seam(verdict=False):
            raise RuntimeError("boom")

    assert facade.active_seam is before


def test_same_seam_object_can_be_entered_twice_in_a_row() -> None:
    before = facade.active_seam
    seam = acs_seam(verdict=False)

    with seam:
        pass
    with seam:
        assert facade.active_seam is not before

    assert facade.active_seam is before


def test_decorator_restores_after_decorated_call() -> None:
    before = facade.active_seam

    @acs_seam(verdict=False)
    def decorated() -> bool:
        return facade.active_seam is not before

    assert decorated() is True
    assert facade.active_seam is before


@pytest.mark.asyncio
async def test_decorator_restores_after_async_call() -> None:
    before = facade.active_seam

    @acs_seam(verdict=False)
    async def decorated() -> bool:
        return facade.active_seam is not before

    assert await decorated() is True
    assert facade.active_seam is before


def test_unknown_verb_is_rejected_at_construction() -> None:
    with pytest.raises(ValueError):
        acs_seam(verbs={"use", "teleport"})


@pytest.mark.parametrize("after_revert", [False, True])
@pytest.mark.parametrize("mode", MODES)
def test_context_time_part_follows_the_mode(mode: AcsMode, after_revert: bool) -> None:
    context = AcsSeam(verdict=True, verbs=None, mode=mode, after_revert=after_revert).context(_user())

    activating = mode in (AcsMode.ACTIVATING, AcsMode.ENFORCE)
    assert context.time.value is not None
    assert context.time.value.mode == mode
    assert context.time.value.epoch == 1
    assert context.time.value.first_activating_epoch == (1 if activating or after_revert else None)


def test_context_carries_the_user() -> None:
    user = _user()

    context = AcsSeam(verdict=True, verbs=None, mode=AcsMode.LEGACY, after_revert=False).context(user)

    assert context.caller.user is user
    assert context.effective_subject.user is user


@pytest.mark.parametrize("mode", [AcsMode.LEGACY, AcsMode.ENFORCE])
@pytest.mark.parametrize(
    ("seam_verbs", "abilities"),
    [(None, ["read", "write", "delete"]), (set(), []), ({"view"}, ["read"])],
)
def test_the_seam_page_reader_gives_the_abilities_of_the_seam_verbs(mode, seam_verbs, abilities) -> None:
    user = _user()
    created = Assistant(id="a1", name="n", description="d", system_prompt="s", project="p", creator=user.id)

    with acs_seam(mode=mode, verbs=seam_verbs):
        access = seam_list_access(user, Assistant, "assistant.list")
        read = page_user_abilities(access, [PageRow(item=created, verbs=["MANAGE"])])

    assert read == [abilities]


def test_the_seam_answers_every_method_of_the_facade_and_the_seam_protocols() -> None:
    declared = {
        name
        for protocol in (facade.AcsFacade, facade.Seam)
        for name, member in vars(protocol).items()
        if callable(member) and not name.startswith("_")
    }

    assert declared
    assert declared <= set(AcsSeam.__dict__)
