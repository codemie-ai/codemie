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

from codemie.rest_api.security.user import User
from codemie_acs.rest_api.schemas import AcsMode
from codemie_acs.service import facade
from codemie_acs.service.context import make_context
from codemie_acs.service.decision import HeldPermissions
from tests.codemie_acs.capture import set_mode

SITE = "/v1/acs/capabilities"
READER = User(id="reader", username="reader", name="Reader")


def test_each_mode_asks_the_implementation_that_decides_for_it(sync_engine, monkeypatch):
    legacy = facade.implementation(AcsMode.LEGACY)
    native = facade.implementation(AcsMode.ACTIVATING)
    asked: list[str] = []

    def recorder(name: str):
        def held_permissions(context, project_name) -> HeldPermissions:
            asked.append(name)
            return HeldPermissions(frozenset(), {})

        return held_permissions

    monkeypatch.setattr(legacy, "held_permissions", recorder("legacy"))
    monkeypatch.setattr(native, "held_permissions", recorder("native"))

    asked_by_mode = {}
    for mode in AcsMode:
        set_mode(sync_engine, mode)
        asked.clear()
        facade.capabilities(make_context(READER, "corr"), None, SITE)
        asked_by_mode[mode] = list(asked)

    assert asked_by_mode == {
        AcsMode.LEGACY: ["legacy"],
        AcsMode.SHADOW: ["legacy"],
        AcsMode.ACTIVATING: ["native"],
        AcsMode.ENFORCE: ["native"],
    }
