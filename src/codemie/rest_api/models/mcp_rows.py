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

"""MCP server entries stored as child rows of an asset (EPMCDME-16490).

One reusable mechanism for every asset table that keeps its `mcp_servers` list as rows:

* an ORM relationship to the row class (`lazy="selectin"`, `cascade="all, delete-orphan"`,
  `passive_deletes=True`, ordered by `position`), so every load hydrates the rows and every
  `add` / `merge` / `delete` of the parent persists, replaces or cascades them;
* a computed `mcp_servers` property (part of `model_dump`) with a setter that replaces the row
  collection only when the list differs, numbering `position` from the list index;
* an `__init__` shim, so `Parent(mcp_servers=[...])` and `Parent(**parent.model_dump())` work;
* one `before_flush` listener on every `Session`, which hands the new and changed rows of each
  attached row class, paired with their parent, to that class's `on_flush` hook
  (`apply_delete_rule` for assistants and skills).

Rows reach the database only when their parent is added to or merged into a session, so a copy
that is never added writes nothing.

Library coupling (known, accepted in the EPMCDME-16490 review): `attach_mcp_rows` writes to SQLModel's
`__sqlmodel_relationships__`, replaces the parent's `__init__` and registers a process-wide
`before_flush` listener. The listener returns early unless the flush holds a row of an attached class.
A SQLModel or SQLAlchemy upgrade can change this wiring; `test_mcp_rows_wiring_guard.py` fails with an
explicit message when it does. The parent lookup is by exact class, so subclassing an attached model
needs its own `attach_mcp_rows` call.

The row class provides `from_entry(entry, position) -> row` (entry may be a dict or a model) and
`to_entry() -> entry`, an integer `position` column and a foreign key to the parent table.
"""

from __future__ import annotations

import functools
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError, computed_field
from sqlalchemy import delete, event, inspect as sa_inspect, select
from sqlalchemy.orm import Session, lazyload, relationship
from sqlmodel import Relationship, SQLModel

from codemie.configs.logger import logger
from codemie.rest_api.models.mcp_config import MCPConfig

ROWS_ATTR = "mcp_server_rows"

# on_flush(session, [(parent or None, row), ...]) for the new and changed rows of one row class.
FlushHook = Callable[[Session, list[tuple[Any, Any]]], None]


@dataclass(frozen=True)
class _Attachment:
    parent_cls: type
    row_cls: type
    on_flush: FlushHook | None


_ATTACHMENTS: dict[type, _Attachment] = {}  # by parent class


def _attachment(instance: Any) -> _Attachment:
    attachment = _ATTACHMENTS.get(type(instance))
    if attachment is None:
        raise TypeError(f"{type(instance).__name__} has no MCP rows attached; call attach_mcp_rows() first")
    return attachment


def _entry_or_none(row: Any) -> Any:
    """The row as an entry, or None when it no longer validates as `MCPServerDetails`.

    The old JSON column type skipped such entries on read, so a legacy entry that fails validation (a command
    outside the allowed list, a malformed config) must not turn every load of its asset into a 500. The row
    stays in the table until the list is next saved. Only ids and error locations are logged: entries can
    hold credentials.
    """
    try:
        return row.to_entry()
    except ValidationError as exc:
        logger.warning(
            f"MCP server row skipped, it does not validate: table={type(row).__tablename__}, row_id={row.id}, "
            f"fields={sorted({'.'.join(map(str, err['loc'])) for err in exc.errors()})}"
        )
        return None


class McpRowsMixin(SQLModel):
    """Gives a table class the computed `mcp_servers` list backed by its attached row collection."""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def mcp_servers(self) -> list[Any]:
        return self._read_mcp_servers()

    @mcp_servers.setter
    def mcp_servers(self, entries: list[Any] | None) -> None:
        self._write_mcp_servers(entries)

    # A table class may re-declare `mcp_servers` with a typed return (for OpenAPI) and delegate here.
    def _read_mcp_servers(self) -> list[Any]:
        _attachment(self)
        return [entry for entry in map(_entry_or_none, getattr(self, ROWS_ATTR)) if entry is not None]

    def _write_mcp_servers(self, entries: list[Any] | None) -> None:
        attachment = _attachment(self)
        new_rows = [attachment.row_cls.from_entry(entry, position) for position, entry in enumerate(entries or [])]
        current = getattr(self, ROWS_ATTR)
        # An unreadable stored row compares as None, so it never equals a new entry and is replaced.
        if [_entry_or_none(row) for row in current] == [row.to_entry() for row in new_rows]:
            return
        if getattr(self, "id", None):
            # `update()` merges a detached copy, which leaves these objects transient: without the
            # parent id a second merge of the same copy would write a NULL foreign key over the rows.
            fk = _parent_fk_attr(attachment)
            for row in new_rows:
                setattr(row, fk, self.id)
        setattr(self, ROWS_ATTR, new_rows)


def attach_mcp_rows(parent_cls: type, row_cls: type, *, on_flush: FlushHook | None = None) -> None:
    """Wire `row_cls` rows into `parent_cls` (a `table=True` subclass of `McpRowsMixin`).

    Adds the `mcp_server_rows` relationship, routes `mcp_servers=` in `__init__` to the property
    setter, and registers `on_flush` (the delete rule) for new and changed `row_cls` rows.
    """
    if not issubclass(parent_cls, McpRowsMixin):
        raise TypeError(f"{parent_cls.__name__} must subclass McpRowsMixin")
    if parent_cls in _ATTACHMENTS:
        raise ValueError(f"MCP rows already attached to {parent_cls.__name__}")

    rel = relationship(
        row_cls,
        lazy="selectin",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by=row_cls.position,
    )
    setattr(parent_cls, ROWS_ATTR, rel)  # DeclarativeMeta adds it to the mapper
    # SQLModel.__setattr__ hands names it does not know as relationships to pydantic, which rejects them.
    parent_cls.__sqlmodel_relationships__[ROWS_ATTR] = Relationship(sa_relationship=rel)

    original_init = parent_cls.__init__

    @functools.wraps(original_init)
    def init_with_mcp_servers(self, **data: Any) -> None:
        entries = data.pop("mcp_servers", None)
        original_init(self, **data)
        if entries:
            self.mcp_servers = entries

    parent_cls.__init__ = init_with_mcp_servers
    _ATTACHMENTS[parent_cls] = _Attachment(parent_cls=parent_cls, row_cls=row_cls, on_flush=on_flush)


def without_mcp_rows(parent_cls: type) -> Any:
    """Loader option that skips the `selectin` query of the rows, for loads that never read the servers.

    The rows stay unloaded (not empty), so saving such an object leaves them untouched: `add` flushes
    no change for an unloaded collection and `merge` skips it. Reading `mcp_servers` lazy-loads
    inside the session and raises once the object is detached, so use it only where the objects
    neither leave the loader nor have their servers read.
    """
    if parent_cls not in _ATTACHMENTS:
        raise TypeError(f"{parent_cls.__name__} has no MCP rows attached; call attach_mcp_rows() first")
    return lazyload(getattr(parent_cls, ROWS_ATTR))


def load_mcp_rows(instance: Any) -> None:
    """Load the rows a `without_mcp_rows` load left unloaded."""
    _attachment(instance)
    getattr(instance, ROWS_ATTR)


def _changed_rows(session: Session) -> dict[type, list[tuple[Any, Any]]]:
    """New and changed rows of every attached row class, each paired with its parent if known."""
    row_classes = {a.row_cls for a in _ATTACHMENTS.values() if a.on_flush is not None}
    if not row_classes:
        return {}
    touched = [obj for obj in (*session.new, *session.dirty) if type(obj) in row_classes]
    if not touched:
        return {}
    parent_of: dict[int, Any] = {}
    for obj in (*session.new, *session.dirty):
        if type(obj) in _ATTACHMENTS and ROWS_ATTR in sa_inspect(obj).dict:  # never lazy-load here
            for row in getattr(obj, ROWS_ATTR):
                parent_of[id(row)] = obj
    grouped: dict[type, list[tuple[Any, Any]]] = {}
    for row in touched:
        grouped.setdefault(type(row), []).append((parent_of.get(id(row)), row))
    return grouped


def _replaced_parents(session: Session, attachment: _Attachment) -> list[Any]:
    """Saved parents of this class whose loaded row collection was replaced or changed, sorted by id."""
    parents = []
    for obj in session.dirty:
        if type(obj) is not attachment.parent_cls or not getattr(obj, "id", None):
            continue
        state = sa_inspect(obj)
        if ROWS_ATTR in state.dict and state.attrs[ROWS_ATTR].history.has_changes():  # never lazy-load here
            parents.append(obj)
    return sorted(parents, key=lambda p: p.id)


def _serialise_row_replacement(session: Session) -> None:
    """Lock each parent whose rows are being replaced, then delete the stored rows this session never loaded.

    Two overlapping saves of one asset both load the stored rows and replace them. The ORM deletes rows by
    primary key, so whichever commits second deletes nothing (the first save already replaced those rows)
    and both new sets are inserted: the asset shows and runs both lists. Here the parent row is locked
    first (FOR UPDATE, in id order, before the catalogue key-share locks, the same order as the workflow
    hook), so a second save waits for the first to commit; then the rows stored under the asset that this
    session did not load, that is the ones the first save inserted, are deleted by asset id. The loaded rows
    are left to the ORM's own orphan delete. With the lock held, a save that finds nothing new to delete
    behaves as before.
    """
    for attachment in _ATTACHMENTS.values():
        parents = _replaced_parents(session, attachment)
        if not parents:
            continue
        parent_cls = attachment.parent_cls
        session.execute(
            select(parent_cls.id)
            .where(parent_cls.id.in_([p.id for p in parents]))
            .order_by(parent_cls.id)
            .with_for_update()
        )
        fk = getattr(attachment.row_cls, _parent_fk_attr(attachment))
        row_id = attachment.row_cls.id
        for parent in parents:
            history = sa_inspect(parent).attrs[ROWS_ATTR].history
            loaded = [row.id for row in (*history.unchanged, *history.deleted) if row.id]
            query = delete(attachment.row_cls.__table__).where(fk == parent.id)
            if loaded:
                query = query.where(row_id.not_in(loaded))
            session.execute(query)


@event.listens_for(Session, "before_flush")
def _apply_row_hooks(session: Session, flush_context: Any, instances: Any) -> None:  # noqa: ARG001 - SQLAlchemy event signature
    _serialise_row_replacement(session)
    hooks = {a.row_cls: a.on_flush for a in _ATTACHMENTS.values() if a.on_flush is not None}
    for row_cls, pairs in _changed_rows(session).items():
        hooks[row_cls](session, pairs)


# --- delete rule -----------------------------------------------------------------------------------


def _existing_config_ids(session: Session, ids: list[str]) -> set[str]:
    """The ids (sorted by the caller) still in the catalogue, key-share-locked in id order until commit.

    FOR KEY SHARE is the weakest row lock that still blocks a concurrent DELETE of the config (which is
    what this rule protects against) and does not wait for non-key updates such as a token rotation.
    """
    query = (
        select(MCPConfig.id)
        .where(MCPConfig.id.in_(ids))
        .order_by(MCPConfig.id)
        .with_for_update(read=True, key_share=True)
    )
    return set(session.execute(query).scalars())


def _parent_fk_attr(attachment: _Attachment) -> str:
    """The row attribute holding the parent id (the column with a foreign key to the parent table)."""
    parent_table = attachment.parent_cls.__table__
    for column in attachment.row_cls.__table__.columns:
        if any(fk.column.table is parent_table for fk in column.foreign_keys):
            return column.key
    raise TypeError(f"{attachment.row_cls.__name__} has no foreign key to {parent_table.name}")


def _asset_id(parent: Any, row: Any) -> Any:
    if parent is not None:
        return parent.id
    for attachment in _ATTACHMENTS.values():
        if attachment.row_cls is type(row):
            return getattr(row, _parent_fk_attr(attachment), None)
    return None


def _drop_row(session: Session, parent: Any, row: Any) -> None:
    if parent is not None:
        getattr(parent, ROWS_ATTR).remove(row)  # delete-orphan: a pending row is expunged, a stored one deleted
        return
    state = sa_inspect(row)
    if state.pending:
        session.expunge(row)
    elif state.persistent:
        session.delete(row)


def apply_delete_rule(session: Session, pairs: list[tuple[Any, Any]]) -> None:
    """`on_flush` hook: keep MCP server rows consistent with the `mcp_configs` catalogue.

    One query key-share-locks the referenced config ids in sorted order (no lock-order cycles between
    writers). A custom copy whose config is gone keeps its entry with `mcp_config_id` NULL; any
    other row (link or disabled) whose config is gone is dropped. Rows without an id are untouched
    (an empty id is stored as NULL). Only asset and config ids are logged: entries can hold credentials.
    """
    from codemie.service.mcp.access_control import entry_row_decision  # deferred: avoids an import cycle

    for _, row in pairs:
        if row.mcp_config_id == "":
            row.mcp_config_id = None
    ids = sorted({row.mcp_config_id for _, row in pairs if row.mcp_config_id})
    if not ids:
        return
    found = _existing_config_ids(session, ids)
    for parent, row in pairs:
        config_id = row.mcp_config_id
        if not config_id or config_id in found:
            continue
        table = type(row).__tablename__
        if entry_row_decision(bool(row.enabled), bool(row.use_custom_config), config_id, found) == "keep_without_id":
            row.mcp_config_id = None
            logger.warning(
                f"MCP config missing, custom copy kept without its id: table={table}, "
                f"asset_id={_asset_id(parent, row)}, mcp_config_id={config_id}"
            )
        else:
            logger.warning(
                f"MCP config missing, server entry not stored: table={table}, "
                f"asset_id={_asset_id(parent, row)}, mcp_config_id={config_id}"
            )
            _drop_row(session, parent, row)
