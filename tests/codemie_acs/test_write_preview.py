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

from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import insert, update

from codemie_acs.models import acs_assignment, acs_override, acs_override_reason
from codemie_acs.service.mode import AcsMode
from codemie_acs.service.write_service import ProvenanceDifference, ProvenanceRow, WriteScope, preview_native_write
from codemie_acs.vocabulary import OverrideEffect, PermissionClass, RolePermissionSource, SubjectType
from tests.codemie_acs.acs_rows import (
    GRANTED_AT,
    GRANTOR,
    add_lifetime,
    add_override,
    add_permission,
    add_project_name,
    add_role,
    override_reason_id,
)
from tests.codemie_acs.history_rows import start_sync
from tests.codemie_acs.write_rows import (
    PERMISSION_CODE,
    SUBJECT_ID,
    counted_begins,
    deny_override,
    event_ids,
    new_events,
    override_writers,
    reason_ids,
    request_context,
    seed_world,
)

REVOKED_AT = datetime(2026, 6, 1, tzinfo=UTC)
REVOKE_REASON_ID = "revoke-reason"
PROJECT_PERMISSION = "write:project"
PROJECT_ROLE = "write-project-role"
PROJECT_NAME = "write-project"


class RevokeOverrideBlock:
    def __init__(self, override_id: str) -> None:
        self.override_id = override_id

    def __call__(self, scope: WriteScope) -> None:
        scope.session.execute(insert(acs_override_reason).values(id=REVOKE_REASON_ID, reason="revoked in a preview"))
        scope.session.execute(
            update(acs_override)
            .where(acs_override.c.id == self.override_id)
            .values(revoked_at=REVOKED_AT, writer=scope.writer)
        )


class ProjectAssignmentBlock:
    def __init__(self, project_key: int) -> None:
        self.project_key = project_key

    def __call__(self, scope: WriteScope) -> None:
        scope.session.execute(
            insert(acs_assignment).values(
                subject_id=SUBJECT_ID,
                role_code=PROJECT_ROLE,
                project_key=self.project_key,
                grantor_id=GRANTOR,
                granted_at=GRANTED_AT,
            )
        )


def _preview_in(block: ProjectAssignmentBlock, project_name: str | None) -> ProvenanceDifference:
    with request_context():
        return preview_native_write(block, subjects=[(SUBJECT_ID, SubjectType.USER)], project_name=project_name)


def _preview_at_platform(block: Callable[[WriteScope], object], reason_id: str) -> ProvenanceDifference:
    return preview_native_write(
        block, subjects=[(SUBJECT_ID, SubjectType.USER)], project_name=None, reason_id=reason_id
    )


def _values(row: ProvenanceRow, *names: str) -> tuple[object, ...]:
    values = dict(row.values)
    return tuple(values[name] for name in names)


def test_a_preview_reads_the_rows_of_the_project_it_is_given(sync_engine):
    seed_world(sync_engine, AcsMode.ENFORCE, sync=False)
    add_permission(sync_engine, PROJECT_PERMISSION, PermissionClass.PROJECT)
    add_role(sync_engine, PROJECT_ROLE, [(PROJECT_PERMISSION, RolePermissionSource.REGISTRY)])
    project_key = add_lifetime(sync_engine, [SUBJECT_ID])
    add_project_name(sync_engine, project_key, PROJECT_NAME)
    start_sync(sync_engine)
    known = event_ids(sync_engine)
    block = ProjectAssignmentBlock(project_key)

    in_project = _preview_in(block, PROJECT_NAME)
    at_platform = _preview_in(block, None)

    added = [(row.subject_id, dict(row.values)) for row in in_project.added]
    assert [
        (subject_id, values["permission_code"], values["source_id"], values["scope_key"])
        for subject_id, values in added
    ] == [(SUBJECT_ID, PROJECT_PERMISSION, PROJECT_ROLE, project_key)]
    assert in_project.removed == ()
    assert at_platform == ProvenanceDifference(added=(), removed=())
    assert new_events(sync_engine, known) == []


def test_a_preview_returns_added_and_removed_rows_and_commits_nothing(sync_engine):
    seed_world(sync_engine, AcsMode.ENFORCE, sync=False)
    held_id = add_override(sync_engine, SUBJECT_ID, PERMISSION_CODE, OverrideEffect.DENY)
    start_sync(sync_engine)
    known = event_ids(sync_engine)
    block = deny_override()

    def committing(scope: WriteScope) -> str:
        override_id = block(scope)
        scope.session.commit()
        return override_id

    with request_context(), counted_begins() as begins:
        added = _preview_at_platform(committing, block.reason_id)
    with request_context():
        revoked = _preview_at_platform(RevokeOverrideBlock(held_id), REVOKE_REASON_ID)

    assert begins.count == 1
    assert block.calls == 1
    assert [
        (row.subject_id, row.subject_type, _values(row, "source_id", "deny", "reason_id")) for row in added.added
    ] == [(SUBJECT_ID, SubjectType.USER, (block.override_id, True, block.reason_id))]
    assert added.removed == ()
    assert revoked.added == ()
    assert [(row.subject_id, _values(row, "source_id", "reason_id")) for row in revoked.removed] == [
        (SUBJECT_ID, (held_id, override_reason_id(held_id)))
    ]
    assert override_writers(sync_engine) == {held_id: None}
    assert reason_ids(sync_engine) == {override_reason_id(held_id)}
    assert new_events(sync_engine, known) == []
