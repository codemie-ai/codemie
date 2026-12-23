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

from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import uuid4

from codemie_acs.repository.locks import AcsLockKey, xact_lock
from codemie_acs.repository.override import (
    OverrideRow,
    copy_reason,
    insert_override,
    read_next_uncopied_deny,
)
from codemie_acs.repository.registry import read_revision
from codemie_acs.service.registry.shipped import REGISTRY_SYNC_LABEL
from codemie_acs.service.write_service import WriteScope, run_native_write
from codemie_acs.vocabulary import OverrideEffect


def copy_denies(successors: Mapping[str, str], revision: int) -> None:
    copied = True
    while copied:
        copied = _copy_next_deny(successors, revision)


def _copy_next_deny(successors: Mapping[str, str], revision: int) -> bool:
    reason_id = str(uuid4())

    def block(scope: WriteScope) -> bool:
        connection = scope.session.connection()
        xact_lock(connection, AcsLockKey.REGISTRY)
        database_revision = read_revision(connection)
        if database_revision is not None and database_revision >= revision:
            return False
        now = datetime.now(UTC)
        source = read_next_uncopied_deny(connection, successors, now)
        if source is None:
            return False
        copy_reason(connection, source.reason_id, reason_id)
        row = OverrideRow(
            subject_id=source.subject_id,
            permission_code=successors[source.permission_code],
            effect=OverrideEffect.DENY,
            expires_at=source.expires_at,
            reason_id=reason_id,
            grantor_id=REGISTRY_SYNC_LABEL,
            granted_at=now,
        )
        insert_override(connection, row, scope.writer)
        return True

    return run_native_write(block, reason_id=reason_id)
