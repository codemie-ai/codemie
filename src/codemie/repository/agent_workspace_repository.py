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

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Optional
from uuid import uuid4

from sqlalchemy import ColumnElement, func, update
from sqlmodel import Session, col, delete, select

from codemie.repository.sql_insert import dialect_insert
from codemie.service.file_service.blob_ref_rules import source_blob_owner
from codemie.rest_api.models.agent_workspace import (
    AgentWorkspace,
    AgentWorkspaceFile,
    AgentWorkspaceFolderOwner,
)


class SeedOutcome(str, Enum):
    SEEDED = "seeded"
    ALREADY_SEEDED = "already_seeded"
    COLLISION = "collision"


@dataclass(frozen=True)
class SeedFileReference:
    """A workspace file that points at a seeding source's blob instead of holding its own copy; ``path`` is the
    workspace path."""

    path: str
    blob_name: str
    mime_type: str
    checksum: str
    size: int


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class WorkspaceSyncConflict(Exception):
    """A sync_state transition was refused: the row moved on (stale version, wrong state or unconfirmed sha256)."""


_SYNCED = "synced"
_WORKSPACE_ROOT = "/var/work/workspace"  # the sandbox folder (the file contract's WORKSPACE_ROOT)
_PENDING_PUT = "pending_put"
_REFUSED = "refused"  # a sandbox file over the sync limit: no content, deleted like a synced file

# Minion notes kept per workspace until the next message carries them (comment 2618642): a bounded list of short lines.
MINION_NOTES_LIMIT = 20
MINION_NOTE_CHARS = 300


def _live_record_conditions() -> list[ColumnElement]:
    """What makes a row a live record that downloads may rest on (D22, AC3e): not soft-deleted, not
    over the sync limit (a refused file's old blob is not served, as the workspace read refuses it), and not a
    turn-artifact card, which reads through the record it references and grants nothing by itself."""
    return [
        AgentWorkspaceFile.deleted_at.is_(None),
        col(AgentWorkspaceFile.sync_state) != _REFUSED,
        AgentWorkspaceFile.reference_path.is_(None),
    ]


class AgentWorkspaceRepository:
    def get_by_id_for_user(self, workspace_id: str, user_id: str) -> Optional[AgentWorkspace]:
        with Session(AgentWorkspace.get_engine()) as session:
            statement = select(AgentWorkspace).where(
                AgentWorkspace.id == workspace_id, AgentWorkspace.user_id == user_id
            )
            return session.exec(statement).first()

    def get_by_conversation_for_user(self, conversation_id: str, user_id: str) -> Optional[AgentWorkspace]:
        with Session(AgentWorkspace.get_engine()) as session:
            statement = select(AgentWorkspace).where(
                AgentWorkspace.conversation_id == conversation_id,
                AgentWorkspace.user_id == user_id,
            )
            return session.exec(statement).first()

    def list_for_user(self, user_id: str) -> list[AgentWorkspace]:
        with Session(AgentWorkspace.get_engine()) as session:
            statement = (
                select(AgentWorkspace)
                .where(AgentWorkspace.user_id == user_id)
                .order_by(AgentWorkspace.update_date.desc())
            )
            return list(session.exec(statement).all())

    def save_workspace(self, workspace: AgentWorkspace) -> AgentWorkspace:
        workspace.save()
        return workspace

    def get_file(self, workspace_id: str, path: str, include_deleted: bool = False) -> Optional[AgentWorkspaceFile]:
        with Session(AgentWorkspaceFile.get_engine()) as session:
            statement = select(AgentWorkspaceFile).where(
                AgentWorkspaceFile.workspace_id == workspace_id,
                AgentWorkspaceFile.path == path,
            )
            if not include_deleted:
                statement = statement.where(AgentWorkspaceFile.deleted_at.is_(None))
            # A staged upload may share the path of a live row: the live row owns the path, so it comes first.
            statement = statement.order_by(col(AgentWorkspaceFile.sync_state) == _PENDING_PUT)
            return session.exec(statement).first()

    def find_by_blob(
        self,
        workspace_id: str,
        blob_owner: str,
        blob_name: str,
        mime_type: str | None = None,
    ) -> Optional[AgentWorkspaceFile]:
        with Session(AgentWorkspaceFile.get_engine()) as session:
            conditions = [
                AgentWorkspaceFile.workspace_id == workspace_id,
                AgentWorkspaceFile.blob_owner == blob_owner,
                AgentWorkspaceFile.blob_name == blob_name,
                # Deliberately no deleted_at filter — see D-4.
            ]
            if mime_type is not None:
                conditions.append(AgentWorkspaceFile.mime_type == mime_type)
            return session.exec(select(AgentWorkspaceFile).where(*conditions)).first()

    def find_live_by_blob(
        self, workspace_id: str, blob_owner: str, blob_name: str, mime_type: str | None = None
    ) -> AgentWorkspaceFile | None:
        """A live (not soft-deleted) row of the workspace pointing at this blob; the D22 download lookup. ``mime_type``
        narrows it the same way ``find_by_blob`` does, so an owner's download keeps the mime rule."""
        with Session(AgentWorkspaceFile.get_engine()) as session:
            conditions = [
                AgentWorkspaceFile.workspace_id == workspace_id,
                AgentWorkspaceFile.blob_owner == blob_owner,
                AgentWorkspaceFile.blob_name == blob_name,
                *_live_record_conditions(),
            ]
            if mime_type is not None:
                conditions.append(AgentWorkspaceFile.mime_type == mime_type)
            return session.exec(select(AgentWorkspaceFile).where(*conditions)).first()

    def get_by_id(self, workspace_id: str) -> AgentWorkspace | None:
        with Session(AgentWorkspace.get_engine()) as session:
            return session.exec(select(AgentWorkspace).where(AgentWorkspace.id == workspace_id)).first()

    def list_files(self, workspace_id: str, include_deleted: bool = False) -> list[AgentWorkspaceFile]:
        with Session(AgentWorkspaceFile.get_engine()) as session:
            statement = select(AgentWorkspaceFile).where(AgentWorkspaceFile.workspace_id == workspace_id)
            if not include_deleted:
                statement = statement.where(AgentWorkspaceFile.deleted_at.is_(None))
            statement = statement.order_by(AgentWorkspaceFile.path.asc())
            return list(session.exec(statement).all())

    def save_file(self, workspace_file: AgentWorkspaceFile) -> AgentWorkspaceFile:
        if not workspace_file.id:
            workspace_file.id = str(uuid4())

        now = datetime.now(UTC).replace(tzinfo=None)
        if not workspace_file.date:
            workspace_file.date = now
        workspace_file.update_date = now

        with Session(AgentWorkspaceFile.get_engine()) as session:
            session.add(workspace_file)
            session.commit()
            session.refresh(workspace_file)
            return workspace_file

    def seed_references(
        self, workspace_id: str, source_kind: str, source_id: str, folder: str, files: list[SeedFileReference]
    ) -> SeedOutcome:
        """Record the source as owner of ``folder`` and add rows pointing at its blobs, in one transaction.

        Nothing is committed unless every statement succeeds, so an interrupted call leaves no state behind.
        Existing rows (live or soft-deleted) at a target path are never touched. An unknown ``source_kind`` raises
        ValueError before anything is written.
        """
        blob_owner = source_blob_owner(source_kind, source_id)
        now = _utcnow()
        with Session(AgentWorkspaceFolderOwner.get_engine()) as session:
            claimed = session.execute(
                dialect_insert(session, AgentWorkspaceFolderOwner.__table__)
                .values(
                    id=str(uuid4()),
                    date=now,
                    update_date=now,
                    workspace_id=workspace_id,
                    source_kind=source_kind,
                    source_id=source_id,
                    folder=folder,
                )
                .on_conflict_do_nothing()
            )
            if claimed.rowcount == 0:
                session.rollback()
                same_source = session.exec(
                    select(AgentWorkspaceFolderOwner.id).where(
                        AgentWorkspaceFolderOwner.workspace_id == workspace_id,
                        AgentWorkspaceFolderOwner.source_kind == source_kind,
                        AgentWorkspaceFolderOwner.source_id == source_id,
                    )
                ).first()
                return SeedOutcome.ALREADY_SEEDED if same_source is not None else SeedOutcome.COLLISION

            if files:
                rows = [
                    {
                        "id": str(uuid4()),
                        "date": now,
                        "update_date": now,
                        "workspace_id": workspace_id,
                        "path": reference.path,
                        "blob_owner": blob_owner,
                        "blob_name": reference.blob_name,
                        "mime_type": reference.mime_type,
                        "checksum": reference.checksum,
                        "size": reference.size,
                        "version": 1,
                        "deleted_at": None,
                    }
                    for reference in files
                ]
                session.execute(dialect_insert(session, AgentWorkspaceFile.__table__).on_conflict_do_nothing(), rows)
            session.commit()
            return SeedOutcome.SEEDED

    def get_folder_owner(self, workspace_id: str, source_kind: str, source_id: str) -> AgentWorkspaceFolderOwner | None:
        with Session(AgentWorkspaceFolderOwner.get_engine()) as session:
            statement = select(AgentWorkspaceFolderOwner).where(
                AgentWorkspaceFolderOwner.workspace_id == workspace_id,
                AgentWorkspaceFolderOwner.source_kind == source_kind,
                AgentWorkspaceFolderOwner.source_id == source_id,
            )
            return session.exec(statement).first()

    def claim_folder_owner(self, workspace_id: str, source_kind: str, source_id: str, folder: str) -> bool:
        """Record ``source_id`` as owner of ``folder``; True when this call created the record."""
        now = _utcnow()
        with Session(AgentWorkspaceFolderOwner.get_engine()) as session:
            claimed = session.execute(
                dialect_insert(session, AgentWorkspaceFolderOwner.__table__)
                .values(
                    id=str(uuid4()),
                    date=now,
                    update_date=now,
                    workspace_id=workspace_id,
                    source_kind=source_kind,
                    source_id=source_id,
                    folder=folder,
                )
                .on_conflict_do_nothing()
            )
            session.commit()
            return claimed.rowcount > 0

    def release_folder_owner(self, workspace_id: str, source_kind: str, source_id: str) -> None:
        with Session(AgentWorkspaceFolderOwner.get_engine()) as session:
            session.execute(
                delete(AgentWorkspaceFolderOwner).where(
                    AgentWorkspaceFolderOwner.workspace_id == workspace_id,
                    AgentWorkspaceFolderOwner.source_kind == source_kind,
                    AgentWorkspaceFolderOwner.source_id == source_id,
                )
            )
            session.commit()

    def list_folder_owners(self, source_kind: str, workspace_id: str | None = None) -> list[AgentWorkspaceFolderOwner]:
        """Owner records of one kind, for one workspace or (``workspace_id=None``) for every workspace."""
        with Session(AgentWorkspaceFolderOwner.get_engine()) as session:
            statement = select(AgentWorkspaceFolderOwner).where(AgentWorkspaceFolderOwner.source_kind == source_kind)
            if workspace_id is not None:
                statement = statement.where(AgentWorkspaceFolderOwner.workspace_id == workspace_id)
            return list(session.exec(statement).all())

    def soft_delete_file_by_id(self, workspace_id: str, file_id: str, deleted_at: datetime) -> bool:
        """Soft-delete one live row by its id; False when it is missing or already deleted."""
        return self._try_transition(
            file_id,
            [AgentWorkspaceFile.workspace_id == workspace_id, AgentWorkspaceFile.deleted_at.is_(None)],
            {"deleted_at": deleted_at},
        )

    def restore_file_by_id(self, workspace_id: str, file_id: str, deleted_at: datetime) -> bool:
        """Undelete one row by its id only while it still carries exactly this ``deleted_at``."""
        return self._try_transition(
            file_id,
            [AgentWorkspaceFile.workspace_id == workspace_id, AgentWorkspaceFile.deleted_at == deleted_at],
            {"deleted_at": None},
        )

    def user_references_blob(self, user_id: str, blob_owner: str, blob_name: str) -> bool:
        """True when a live file row in a workspace owned by ``user_id`` points at this blob."""
        with Session(AgentWorkspaceFile.get_engine()) as session:
            statement = (
                select(AgentWorkspaceFile.id)
                .join(AgentWorkspace, AgentWorkspace.id == AgentWorkspaceFile.workspace_id)
                .where(
                    AgentWorkspace.user_id == user_id,
                    AgentWorkspaceFile.blob_owner == blob_owner,
                    AgentWorkspaceFile.blob_name == blob_name,
                    AgentWorkspaceFile.deleted_at.is_(None),
                )
                .limit(1)
            )
            return session.exec(statement).first() is not None

    def find_live_by_blob_for_user(
        self, user_id: str, blob_owner: str, blob_name: str, mime_type: str | None = None
    ) -> AgentWorkspaceFile | None:
        """A live row, in any workspace the user owns, pointing at this blob: the D2 lookup of a source blob. The mime
        type narrows it as ``find_live_by_blob`` does."""
        with Session(AgentWorkspaceFile.get_engine()) as session:
            conditions = [
                AgentWorkspace.user_id == user_id,
                AgentWorkspaceFile.blob_owner == blob_owner,
                AgentWorkspaceFile.blob_name == blob_name,
                *_live_record_conditions(),
            ]
            if mime_type is not None:
                conditions.append(AgentWorkspaceFile.mime_type == mime_type)
            statement = (
                select(AgentWorkspaceFile)
                .join(AgentWorkspace, AgentWorkspace.id == AgentWorkspaceFile.workspace_id)
                .where(*conditions)
                .limit(1)
            )
            return session.exec(statement).first()

    def soft_delete_file(self, workspace_id: str, path: str) -> bool:
        with Session(AgentWorkspaceFile.get_engine()) as session:
            statement = select(AgentWorkspaceFile).where(
                AgentWorkspaceFile.workspace_id == workspace_id,
                AgentWorkspaceFile.path == path,
                AgentWorkspaceFile.deleted_at.is_(None),
            )
            workspace_file = session.exec(statement).first()
            if not workspace_file:
                return False

            now = datetime.now(UTC).replace(tzinfo=None)
            workspace_file.deleted_at = now
            workspace_file.update_date = now
            session.add(workspace_file)
            # The turn cards that read through this file go with it: a card never outlives its source (AC3e)
            cards = session.exec(
                select(AgentWorkspaceFile).where(
                    AgentWorkspaceFile.workspace_id == workspace_id,
                    AgentWorkspaceFile.reference_path == path,
                    AgentWorkspaceFile.deleted_at.is_(None),
                )
            ).all()
            for card in cards:
                card.deleted_at = now
                card.update_date = now
                session.add(card)
            session.commit()
            return True

    def delete_by_execution_id(self, execution_id: str, user_id: str) -> bool:
        """Delete the (execution_id, user) workspace and all its file rows; False when none exists.

        Workflow runs key their workspace by execution id as the conversation id. Blobs are not touched;
        folder-owner rows are removed by the foreign-key cascade.
        """
        with Session(AgentWorkspace.get_engine()) as session:
            statement = select(AgentWorkspace).where(
                AgentWorkspace.conversation_id == execution_id,
                AgentWorkspace.user_id == user_id,
            )
            workspace = session.exec(statement).first()
            if workspace is None:
                return False

            session.exec(delete(AgentWorkspaceFile).where(col(AgentWorkspaceFile.workspace_id) == workspace.id))
            session.delete(workspace)
            session.commit()
            return True

    # sync_state transitions (EPMCDME-18557). Each is one compare-and-set UPDATE on the row: panel writes name the
    # version the caller observed, sandbox confirmations name the sha256 the sandbox reports. A refused transition
    # raises WorkspaceSyncConflict and writes nothing.

    def mark_pending_put(self, file_id: str, expected_version: int) -> None:
        """Panel upload or overwrite: synced or pending_put -> pending_put, version + 1."""
        self._transition(
            file_id,
            conditions=[
                AgentWorkspaceFile.version == expected_version,
                AgentWorkspaceFile.deleted_at.is_(None),
                col(AgentWorkspaceFile.sync_state).in_([_SYNCED, _PENDING_PUT]),
            ],
            values={"sync_state": _PENDING_PUT, "version": AgentWorkspaceFile.version + 1},
            refusal=f"put on version {expected_version} refused",
        )

    def cancel_pending_put(self, file_id: str, expected_version: int) -> None:
        """Panel delete of an upload no delivery has started on: its file id is not assigned yet, so the sandbox never
        heard of it and the row is withdrawn here, with no sandbox delete. A delivery that names the id first wins; the
        cancel is then refused and the caller says the file is busy."""
        self._transition(
            file_id,
            conditions=[
                AgentWorkspaceFile.version == expected_version,
                AgentWorkspaceFile.deleted_at.is_(None),
                AgentWorkspaceFile.sync_state == _PENDING_PUT,
                AgentWorkspaceFile.file_id.is_(None),
            ],
            values={"deleted_at": _utcnow()},
            refusal=f"cancel of the upload on version {expected_version} refused",
        )

    @staticmethod
    def _follow_sandbox_name(row_id: str, delivered_path: str) -> str | None:
        """The path a confirmed put's row takes when the sandbox stored it under a free name (``report (2).md`` for a
        second ``report.md``): the row follows its sandbox name, so the staged upload and the file it sits beside do
        not share a path once the upload is confirmed. None when the name is the row's own, or another live row holds
        it. A deleted row at that path is moved aside, its place taken (it keeps its identity under a marked path)."""
        prefix = f"{_WORKSPACE_ROOT}/"
        if not delivered_path.startswith(prefix):
            return None
        name = delivered_path.removeprefix(prefix)
        with Session(AgentWorkspaceFile.get_engine()) as session:
            row = session.get(AgentWorkspaceFile, row_id)
            if row is None or row.path == name:
                return None
            holder = session.exec(
                select(AgentWorkspaceFile).where(
                    AgentWorkspaceFile.workspace_id == row.workspace_id, AgentWorkspaceFile.path == name
                )
            ).first()
            if holder is not None:
                if holder.deleted_at is None and holder.id != row.id:
                    return None
                holder.path = f"{name}#deleted-{holder.id}"
                session.add(holder)
                session.commit()
            return name

    def mark_put_applied(
        self, row_id: str, sha256: str, delivered_path: str, *, adopt: tuple[str, str] | None = None
    ) -> None:
        """The sandbox confirmed a put of this row at ``delivered_path`` with ``sha256``. The row is synced.

        ``adopt`` is ``(blob owner, blob name)`` of the workspace copy the row reads from from now on (D21, D23). The
        blob identity the row had before (the upload's) is kept as its origin, once, for the AC8a dedupe."""
        adoption = self._adoption_values(adopt)
        new_path = self._follow_sandbox_name(row_id, delivered_path)
        self._refuse_live_path_clash(row_id, new_path)
        if self._try_transition(
            row_id,
            conditions=[
                AgentWorkspaceFile.sync_state == _PENDING_PUT,
                AgentWorkspaceFile.checksum == sha256,
                AgentWorkspaceFile.deleted_at.is_(None),
            ],
            values={
                "sync_state": _SYNCED,
                "confirmed_sha256": sha256,
                "delivered_path": delivered_path,
                **adoption,
                **({"path": new_path} if new_path is not None else {}),
            },
        ):
            return
        raise WorkspaceSyncConflict(f"put of file {row_id!r} confirmed with a sha256 that is not pending")

    @staticmethod
    def _refuse_live_path_clash(row_id: str, new_path: str | None) -> None:
        """A staged upload that shares its path with a live row (the unique index leaves pending_put rows out) must not
        be settled onto that path: only delivery, which gets a free name from the sandbox, may confirm it."""
        with Session(AgentWorkspaceFile.get_engine()) as session:
            row = session.get(AgentWorkspaceFile, row_id)
            if row is None:
                return
            path = new_path if new_path is not None else row.path
            clash = session.exec(
                select(AgentWorkspaceFile.id).where(
                    AgentWorkspaceFile.workspace_id == row.workspace_id,
                    AgentWorkspaceFile.path == path,
                    AgentWorkspaceFile.id != row_id,
                    AgentWorkspaceFile.deleted_at.is_(None),
                    AgentWorkspaceFile.sync_state != _PENDING_PUT,
                )
            ).first()
        if clash is not None:
            raise WorkspaceSyncConflict(f"put of file {row_id!r} would take the path of a live file")

    @staticmethod
    def _adoption_values(adopt: tuple[str, str] | None) -> dict:
        """The column values of a row that moves to a workspace copy: the copy's blob identity, and the uploader's
        identity as the origin the first time (a later copy keeps the first origin)."""
        if adopt is None:
            return {}
        owner, name = adopt
        return {
            "origin_blob_owner": func.coalesce(AgentWorkspaceFile.origin_blob_owner, AgentWorkspaceFile.blob_owner),
            "origin_blob_name": func.coalesce(AgentWorkspaceFile.origin_blob_name, AgentWorkspaceFile.blob_name),
            "blob_owner": owner,
            "blob_name": name,
        }

    def add_minion_notes(self, workspace_id: str, notes: list[str]) -> None:
        """Keep notes the minion has not been told yet (comment 2618642). Bounded: the newest ``MINION_NOTES_LIMIT``
        lines are kept, each cut to ``MINION_NOTE_CHARS``."""
        if not notes:
            return
        with Session(AgentWorkspace.get_engine()) as session:
            workspace = session.exec(select(AgentWorkspace).where(AgentWorkspace.id == workspace_id)).first()
            if workspace is None:
                return
            kept = [*(workspace.pending_notes or []), *(note[:MINION_NOTE_CHARS] for note in notes)]
            workspace.pending_notes = kept[-MINION_NOTES_LIMIT:]
            session.add(workspace)
            session.commit()

    def take_minion_notes(self, workspace_id: str) -> list[str]:
        """The notes waiting for the minion, cleared: the next message carries them (comment 2618642)."""
        with Session(AgentWorkspace.get_engine()) as session:
            workspace = session.exec(select(AgentWorkspace).where(AgentWorkspace.id == workspace_id)).first()
            if workspace is None or not workspace.pending_notes:
                return []
            notes = list(workspace.pending_notes)
            workspace.pending_notes = None
            session.add(workspace)
            session.commit()
            return notes

    def mark_applied(self, file_id: str, sha256: str | None) -> None:
        """Sandbox applied our op: pending_put -> synced when the sandbox confirms our content's sha256."""
        if self._try_transition(
            file_id,
            conditions=[
                AgentWorkspaceFile.sync_state == _PENDING_PUT,
                AgentWorkspaceFile.checksum == sha256,
                AgentWorkspaceFile.deleted_at.is_(None),
            ],
            values={"sync_state": _SYNCED, "confirmed_sha256": sha256},
        ):
            return
        raise WorkspaceSyncConflict(f"applied for file {file_id!r} does not match a pending op")

    def assign_file_id(self, row_id: str, expected_version: int, file_id: str) -> None:
        """Delivery names a put's file id on the row, guarded by the version it read: a panel write that landed
        meanwhile refuses it, so a stale read never overwrites the row (CR-017)."""
        self._transition(
            row_id,
            conditions=[AgentWorkspaceFile.version == expected_version, AgentWorkspaceFile.deleted_at.is_(None)],
            values={"file_id": file_id},
            refusal=f"file id on version {expected_version} refused",
        )

    def _try_transition(self, file_id: str, conditions: list[ColumnElement], values: dict) -> bool:
        with Session(AgentWorkspaceFile.get_engine()) as session:
            result = session.execute(
                update(AgentWorkspaceFile)
                .where(AgentWorkspaceFile.id == file_id, *conditions)
                .values(**values, update_date=_utcnow())
            )
            if result.rowcount != 1:
                session.rollback()
                return False
            session.commit()
            return True

    def _transition(self, file_id: str, conditions: list[ColumnElement], values: dict, refusal: str) -> None:
        if not self._try_transition(file_id, conditions, values):
            raise WorkspaceSyncConflict(f"file {file_id!r}: {refusal}")
