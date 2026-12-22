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

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from codemie_acs.service.context import AcsChannel, SubjectType, get_request_context
from codemie_acs.service.errors import AcsError
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.service.system_context import system_context

LABEL = "registry-sync"


def test_system_context_carries_the_system_subject_and_a_fresh_uuid4_correlation_id():
    with system_context(LABEL) as context:
        assert get_request_context() is context
        assert context.caller == context.effective_subject
        assert context.effective_subject.id == LABEL
        assert context.effective_subject.type is SubjectType.SYSTEM
        assert context.effective_subject.user is None
        assert context.channel is AcsChannel.SYSTEM
        assert context.credential_subject is None
        assert context.delegation_source is None
        assert context.time is None
        assert uuid.UUID(context.correlation_id).version == 4
    with system_context(LABEL) as other:
        assert other.correlation_id != context.correlation_id


def test_system_context_restores_the_previous_context_on_exit_and_on_error():
    assert get_request_context() is None
    with system_context(LABEL):
        pass
    assert get_request_context() is None
    with pytest.raises(RuntimeError), system_context(LABEL):
        raise RuntimeError("boom")
    assert get_request_context() is None


def test_an_unknown_system_label_raises_an_acs_error_and_sets_no_context():
    with pytest.raises(AcsError), system_context("no-such-label"):
        pytest.fail("the body must not run")
    assert get_request_context() is None


def test_sync_writes_under_the_registry_sync_context_and_restores_the_previous_one(sync_engine):
    seen = []

    def write(connection, registry):
        seen.append(get_request_context())

    with patch("codemie_acs.service.registry.sync._write", write):
        sync(SHIPPED_REGISTRY)

    assert len(seen) == 1
    assert seen[0].effective_subject.id == LABEL
    assert seen[0].effective_subject.type is SubjectType.SYSTEM
    assert get_request_context() is None


def test_sync_restores_the_previous_context_when_the_database_refuses_the_write(sync_engine):
    with sync_engine.begin() as connection:
        connection.execute(text("DROP TABLE acs_system_authority"))

    with pytest.raises(ProgrammingError):
        sync(SHIPPED_REGISTRY)

    assert get_request_context() is None
