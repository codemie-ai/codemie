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

import pytest


@pytest.fixture(autouse=True)
def _raw_conversation_row(monkeypatch):
    """The chat path checks READ on the raw row (``Conversation.find_owner_ref``) before the expanding loader. Under
    the session-wide mocked engine that read would build a row from mocks, so it returns a bare row for the requested
    id; the tests patch the Ability (or the whole ``Conversation``) as before."""
    from codemie.rest_api.models.conversation import Conversation

    monkeypatch.setattr(
        Conversation,
        "find_owner_ref",
        classmethod(lambda cls, id_: cls(id=id_, conversation_id=id_, user_id="raw-row-owner")),
    )
