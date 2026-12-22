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
from codemie_acs.api import AcsMode, PageRow, page_row_verbs, page_user_abilities
from codemie_acs.service.decision import row_verbs
from codemie_acs.testing import acs_seam, seam_list_access
from codemie_acs.vocabulary import ObjectType, Verb

LIST_OPERATION = "assistant.list"
PASSIVE_AND_ACTIVATED = [AcsMode.LEGACY, AcsMode.ENFORCE]
ALL_VERBS = frozenset(Verb)


def _user() -> User:
    return User(id="reader-1", username="reader", name="Reader")


def _row() -> PageRow:
    assistant = Assistant(id="a1", name="n", description="d", system_prompt="s", project="p", creator="someone-else")
    return PageRow(item=assistant, verbs=["MANAGE"])


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
@pytest.mark.parametrize("seam_verbs", [None, set(), {"view"}, {"view", "edit"}])
def test_seam_page_reader_gives_the_row_values_of_the_seam_verbs(mode, seam_verbs) -> None:
    held = ALL_VERBS if seam_verbs is None else frozenset(Verb(value) for value in seam_verbs)

    with acs_seam(mode=mode, verbs=seam_verbs):
        access = seam_list_access(_user(), Assistant, LIST_OPERATION)
        [read] = page_row_verbs(access, [_row()])

    expected = row_verbs(ObjectType.ASSISTANT, held)
    assert read.verbs == held
    assert read.operations == expected.operations
    assert read.fields == expected.fields
    assert read.publish_missing == []
    assert read.edit_locked is False


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_seam_page_reader_ignores_the_values_of_the_row(mode) -> None:
    plain = PageRow(item=_row().item)
    loaded = PageRow(item=_row().item, verbs=["VIEW"], operations={"assistant.delete": True}, fields={"name": "write"})

    with acs_seam(mode=mode, verbs={"view"}):
        access = seam_list_access(_user(), Assistant, LIST_OPERATION)

        assert page_row_verbs(access, [loaded]) == page_row_verbs(access, [plain])
        assert page_user_abilities(access, [loaded]) == page_user_abilities(access, [plain])


@pytest.mark.parametrize("mode", PASSIVE_AND_ACTIVATED)
def test_seam_page_reader_gives_one_entry_for_each_row(mode) -> None:
    rows = [_row(), _row(), _row()]

    with acs_seam(mode=mode, verbs={"view"}):
        access = seam_list_access(_user(), Assistant, LIST_OPERATION)

        assert len(page_user_abilities(access, rows)) == 3
        assert len(page_row_verbs(access, rows)) == 3
