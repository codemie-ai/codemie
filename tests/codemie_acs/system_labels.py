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

from dataclasses import replace
from functools import cache
from typing import Final

import pytest
from sqlalchemy.engine import Engine

from codemie_acs.service import registry
from codemie_acs.service.registry.entries import OperationKey, Registry, SystemAuthorityEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.vocabulary import Grade, ObjectType, PrincipalKind
from tests.codemie_acs.acs_rows import add_assignment, add_grant, add_member, add_object, add_subject
from tests.codemie_acs.owned_classes import save_host_less_record

TEST_LABEL: Final = "decision-test-label"
TEST_LABEL_MODULE: Final = "tests/codemie_acs/system_labels.py"
LISTED_ASSISTANT_OPERATION: Final = OperationKey("assistant.read", ObjectType.ASSISTANT)
LISTED_CONVERSATION_OPERATION: Final = OperationKey("conversation.read", ObjectType.CONVERSATION)
LISTED_CONTEXT_OPERATION: Final = OperationKey("data-source.import", None)
LISTED_PROJECT_OPERATION: Final = OperationKey("user.read", None)
LISTED_OWNED_OPERATION: Final = OperationKey("personal-integration.delete", None)
LISTED_OPERATIONS: Final = (
    LISTED_ASSISTANT_OPERATION,
    LISTED_CONVERSATION_OPERATION,
    LISTED_CONTEXT_OPERATION,
    LISTED_PROJECT_OPERATION,
    LISTED_OWNED_OPERATION,
)
DROPPED_OPERATION: Final = LISTED_CONTEXT_OPERATION
LABEL_ASSISTANT_ID: Final = "assistant-of-the-test-label"
LABELLED_REVISION: Final = SHIPPED_REGISTRY.revision + 1
DROPPED_REVISION: Final = SHIPPED_REGISTRY.revision + 2


@cache
def _labelled(base: Registry, revision: int, operations: tuple[OperationKey, ...]) -> Registry:
    entry = SystemAuthorityEntry(TEST_LABEL, (TEST_LABEL_MODULE,), operations)
    return replace(base, revision=revision, system_authorities=(*SHIPPED_REGISTRY.system_authorities, entry))


def declare_test_label(monkeypatch: pytest.MonkeyPatch, base: Registry = SHIPPED_REGISTRY) -> Registry:
    labelled = _labelled(base, LABELLED_REVISION, LISTED_OPERATIONS)
    sync(labelled)
    monkeypatch.setattr(registry, "SHIPPED_REGISTRY", labelled)
    return labelled


def drop_test_label_operation(
    monkeypatch: pytest.MonkeyPatch, labelled: Registry, dropped: OperationKey = DROPPED_OPERATION
) -> Registry:
    kept = tuple(key for key in LISTED_OPERATIONS if key != dropped)
    narrowed = _labelled(labelled, DROPPED_REVISION, kept)
    sync(narrowed)
    monkeypatch.setattr(registry, "SHIPPED_REGISTRY", narrowed)
    return narrowed


def seed_label_subject_rows(engine: Engine, project_key: int, shared_object: tuple[ObjectType, str]) -> str:
    object_type, object_id = shared_object
    add_subject(engine, TEST_LABEL)
    add_member(engine, project_key, TEST_LABEL)
    add_grant(engine, object_id, PrincipalKind.EVERYONE, None, Grade.MANAGE, object_type)
    for role in SHIPPED_REGISTRY.roles:
        add_assignment(engine, TEST_LABEL, role.code)
        add_assignment(engine, TEST_LABEL, role.code, project_key)
    add_object(engine, ObjectType.ASSISTANT, LABEL_ASSISTANT_ID, TEST_LABEL, project_key)
    return save_host_less_record(TEST_LABEL)
