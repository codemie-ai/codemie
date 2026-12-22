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

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final

import pytest
from sqlalchemy import Select
from sqlalchemy.engine import Engine

from codemie_acs.repository import relation
from codemie_acs.service import statements
from codemie_acs.service.registry.entries import OperationKey, SystemAuthorityEntry
from codemie_acs.service.registry.shipped import SHIPPED_REGISTRY
from codemie_acs.service.registry.sync import sync
from codemie_acs.vocabulary import PermissionClass, SubjectType
from tests.codemie_acs.acs_rows import add_lifetime, add_project_name

LABEL: Final = "provenance-test-label"
ANONYMOUS_ID: Final = "anonymous"
PROJECT: Final = "alpha"
SHARED_PERMISSION: Final = "tool:invoke"
LISTED_SHARING_OPERATION: Final = "tool.invoke"
UNLISTED_SHARING_OPERATIONS: Final = frozenset({"tool.invoke-file", "tool.invoke-direct", "tool.invoke-integration"})
LISTED_OTHER_OPERATION: Final = "data-source.import"
LISTED: Final = frozenset({LISTED_SHARING_OPERATION, LISTED_OTHER_OPERATION})
PERMISSION_OF = {entry.name: entry.permission_code for entry in SHIPPED_REGISTRY.operations if entry.type is None}
ANONYMOUS_OPERATIONS = frozenset(
    entry.name
    for entry in SHIPPED_REGISTRY.operations
    if SHIPPED_REGISTRY.permission_classes[entry.permission_code] is PermissionClass.ANONYMOUS
)


@pytest.fixture
def engine(sync_engine) -> Engine:
    entry = SystemAuthorityEntry(
        LABEL, ("tests/codemie_acs/test_permission_provenance_of_system_subjects.py",), _listed_keys()
    )
    labelled = replace(
        SHIPPED_REGISTRY,
        revision=SHIPPED_REGISTRY.revision + 1,
        system_authorities=(*SHIPPED_REGISTRY.system_authorities, entry),
    )
    sync(labelled)
    add_project_name(sync_engine, add_lifetime(sync_engine, ()), PROJECT)
    return sync_engine


def _listed_keys() -> tuple[OperationKey, ...]:
    return tuple(OperationKey(name, None) for name in sorted(LISTED))


def _binds(subject: tuple[str, SubjectType]) -> dict:
    return {
        **relation.subject_binds(*subject),
        relation.TIME_PARAM: datetime.now(UTC),
        relation.PROJECT_NAME_PARAM: PROJECT,
    }


def _scalars(engine: Engine, statement: Select, subject: tuple[str, SubjectType]) -> list:
    with engine.connect() as connection:
        return list(connection.execute(statement, _binds(subject)).scalars())


def _allowed_operations(engine: Engine, subject: tuple[str, SubjectType]) -> set[str]:
    return {
        name
        for name in SHIPPED_REGISTRY.context_operations
        if _scalars(engine, statements.context_statement(name), subject) == [True]
    }


def _provenance(engine: Engine, subject: tuple[str, SubjectType]) -> Counter:
    with engine.connect() as connection:
        rows = connection.execute(relation.permission_provenance(), _binds(subject)).mappings()
        return Counter((row["permission_code"], row["source_id"], row["scope_key"], row["deny"]) for row in rows)


def test_a_system_label_gives_one_provenance_row_for_each_operation_it_lists(engine):
    subject = (LABEL, SubjectType.SYSTEM)

    assert _provenance(engine, subject) == Counter(
        [
            (PERMISSION_OF[LISTED_SHARING_OPERATION], LABEL, None, False),
            (PERMISSION_OF[LISTED_OTHER_OPERATION], LABEL, None, False),
        ]
    )


def test_the_verdict_of_a_system_label_is_yes_exactly_where_its_provenance_has_a_row(engine):
    subject = (LABEL, SubjectType.SYSTEM)

    allowed = _allowed_operations(engine, subject)
    rows = _provenance(engine, subject)

    assert allowed == LISTED
    assert sum(rows.values()) == len(allowed)
    assert {code for code, *_ in rows} == {PERMISSION_OF[name] for name in allowed}


def test_an_operation_that_shares_a_permission_with_a_listed_one_has_no_row_and_no_yes(engine):
    subject = (LABEL, SubjectType.SYSTEM)

    allowed = _allowed_operations(engine, subject)
    rows = _provenance(engine, subject)

    assert not UNLISTED_SHARING_OPERATIONS & allowed
    assert rows[(SHARED_PERMISSION, LABEL, None, False)] == 1


def test_a_user_subject_named_like_the_label_gets_no_provenance_row_from_it(engine):
    assert _provenance(engine, (LABEL, SubjectType.USER)) == Counter()


def test_the_effective_permissions_of_a_system_label_stay_empty(engine):
    assert _scalars(engine, relation.effective_permissions(), (LABEL, SubjectType.SYSTEM)) == []


def test_the_anonymous_subject_gets_one_provenance_row_for_each_operation_its_grants_give(engine):
    subject = (ANONYMOUS_ID, SubjectType.ANONYMOUS)

    allowed = _allowed_operations(engine, subject)
    rows = _provenance(engine, subject)

    assert allowed == ANONYMOUS_OPERATIONS
    assert rows == Counter((PERMISSION_OF[name], ANONYMOUS_ID, None, False) for name in allowed)
