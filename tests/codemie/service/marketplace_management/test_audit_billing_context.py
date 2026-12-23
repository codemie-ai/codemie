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

from concurrent.futures import Future

import pytest

from codemie.configs.logger import current_username, logging_user_id
from codemie.core.dependecies import litellm_context
from codemie.rest_api.security.user_context import get_current_user, set_current_user
from codemie.service.marketplace_management.audit_service import AuditCache
from codemie.service.marketplace_management.models import EntityKind


def _payer():
    return litellm_context.get(None), current_username.get(), logging_user_id.get(None), get_current_user()


@pytest.fixture
def admin_request():
    tokens = [(var, var.set("admin")) for var in (litellm_context, current_username, logging_user_id)]
    set_current_user("admin")
    yield
    set_current_user(None)
    for var, token in tokens:
        var.reset(token)


def test_an_audit_does_not_charge_the_admin_who_starts_it(admin_request, monkeypatch):
    cache = AuditCache()
    payer = Future()
    monkeypatch.setattr(cache, "_claim_run", lambda *_, **__: ("run-1", 0.0))
    monkeypatch.setattr(cache, "run_audit", lambda *_, **__: payer.set_result(_payer()))
    monkeypatch.setattr(cache, "audit_status", lambda _kind: {})

    cache.start_audit(EntityKind.ASSISTANT)

    assert payer.result(timeout=5) == (None, "unknown", None, None)
