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

"""Throwaway parent / row / catalogue models for the MCP rows spike suite (EPMCDME-16490).

They mimic how `Assistant` and `Skill` use `BaseModelWithSQLSupport` (save / update / delete, the
`CommonBaseModel.__init__` table trick) so the spike results transfer. Kept in an importable module
so the bare-script check can load them in a fresh interpreter with nothing else of the app.
"""

from __future__ import annotations

from typing import Any, Optional
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import Column, ForeignKey, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from codemie.clients.postgres import PostgresClient
from codemie.rest_api.models.base import BaseModelWithSQLSupport
from codemie.rest_api.models.mcp_rows import McpRowsMixin, attach_mcp_rows

CONFIGS_TABLE = "spike16490_configs"
PARENTS_TABLE = "spike16490_parents"
ROWS_TABLE = "spike16490_rows"

# The engine the throwaway parent saves through; set by the test fixture or the bare script.
ENGINE: dict[str, Any] = {}

_DEDICATED = ("name", "enabled", "use_custom_config", "mcp_config_id", "config")


class SpikeEntry(BaseModel):
    """Stand-in for `MCPServerDetails`: four dedicated keys, `config`, and the rest goes to `options`."""

    name: str
    enabled: bool = True
    use_custom_config: bool = False
    mcp_config_id: Optional[str] = None
    config: Optional[dict[str, Any]] = None
    description: Optional[str] = None
    command: Optional[str] = None


class SpikeConfig(SQLModel, table=True):
    __tablename__ = CONFIGS_TABLE

    id: str = Field(primary_key=True, max_length=36)
    name: str = ""


class SpikeRow(SQLModel, table=True):
    __tablename__ = ROWS_TABLE

    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True, max_length=36)
    parent_id: Optional[str] = Field(
        default=None,
        sa_column=Column(String, ForeignKey(f"{PARENTS_TABLE}.id", ondelete="CASCADE"), nullable=False, index=True),
    )
    position: int = 0
    mcp_config_id: Optional[str] = Field(
        default=None,
        sa_column=Column(String(36), ForeignKey(f"{CONFIGS_TABLE}.id", ondelete="RESTRICT"), nullable=True),
    )
    enabled: bool = True
    use_custom_config: bool = False
    name: str = ""
    options: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    config: Optional[dict[str, Any]] = Field(default=None, sa_column=Column(JSONB, nullable=True))

    @classmethod
    def from_entry(cls, entry: Any, position: int) -> "SpikeRow":
        data = SpikeEntry.model_validate(entry).model_dump()
        return cls(
            position=position,
            name=data["name"],
            enabled=data["enabled"],
            use_custom_config=data["use_custom_config"],
            mcp_config_id=data["mcp_config_id"],
            config=data["config"] or None,
            options={k: v for k, v in data.items() if k not in _DEDICATED},
        )

    def to_entry(self) -> SpikeEntry:
        return SpikeEntry.model_validate(
            {
                **(self.options or {}),
                "name": self.name,
                "enabled": self.enabled,
                "use_custom_config": self.use_custom_config,
                "mcp_config_id": self.mcp_config_id,
                "config": self.config,
            }
        )


class SpikeParent(BaseModelWithSQLSupport, McpRowsMixin, table=True):
    __tablename__ = PARENTS_TABLE

    name: str = ""
    description: Optional[str] = None

    @classmethod
    def get_engine(cls):
        return ENGINE.get("engine") or PostgresClient.get_engine()


def spike_delete_rule(session, pairs) -> None:
    """Simplified delete rule, only to prove where the hook runs: share-lock the referenced
    catalogue ids in sorted order; a custom copy with a missing id loses the id, any other row with
    a missing id is dropped from its parent."""
    ids = sorted({row.mcp_config_id for _, row in pairs if row.mcp_config_id})
    if not ids:
        return
    found = set(
        session.execute(
            text(f"SELECT id FROM {CONFIGS_TABLE} WHERE id = ANY(:ids) ORDER BY id FOR SHARE"), {"ids": ids}
        ).scalars()
    )
    for parent, row in pairs:
        if not row.mcp_config_id or row.mcp_config_id in found:
            continue
        if row.use_custom_config:
            row.mcp_config_id = None
        elif parent is not None:
            parent.mcp_server_rows.remove(row)


attach_mcp_rows(SpikeParent, SpikeRow, on_flush=spike_delete_rule)
