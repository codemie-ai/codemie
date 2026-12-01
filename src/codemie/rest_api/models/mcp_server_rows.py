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

"""Row models for the MCP servers of an assistant or a skill (EPMCDME-16490).

One row per `MCPServerDetails` entry. Dedicated columns: `name`, `enabled`, `use_custom_config`,
`mcp_config_id` (FK to the catalogue) and `config` (the server config, NULL when empty). `options`
holds every other key of the entry (complement rule, so fields added to `MCPServerDetails` later and
unknown legacy keys need no schema change). The reader rebuilds the entry as
`options || dedicated columns || config` and validates it through `MCPServerDetails`.

Nested secret-bearing values (`settings`, `mcp_connect_auth_token`) are serialised exactly as
`PydanticListType` does for the old JSON column: `model_dump()` plus NULL-byte removal. No new masking.

The relationship, `mcp_servers` property and delete rule are wired by `attach_mcp_rows` in the
assistant and skill models modules.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import Column, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from codemie.rest_api.models.base import _remove_null_bytes
from codemie.rest_api.models.mcp_config import MCPConfig  # noqa: F401  (registers mcp_configs for the FK)

if TYPE_CHECKING:
    from codemie.rest_api.models.assistant import MCPServerDetails

# Entry keys stored in dedicated columns; every other key goes to `options`.
DEDICATED_KEYS = ("name", "enabled", "use_custom_config", "mcp_config_id", "config")


def _entry_model(entry: Any) -> MCPServerDetails:
    from codemie.rest_api.models.assistant import MCPServerDetails  # circular at import time

    return entry if isinstance(entry, MCPServerDetails) else MCPServerDetails.model_validate(entry)


class McpServerRowBase(SQLModel):
    """Columns and converters shared by both row tables (the FK to the parent is per table)."""

    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True, max_length=36)
    position: int = Field(sa_column_kwargs={"nullable": False})
    mcp_config_id: str | None = Field(default=None, foreign_key="mcp_configs.id", ondelete="RESTRICT", nullable=True)
    enabled: bool = Field(default=True, sa_column_kwargs={"nullable": False, "server_default": "true"})
    use_custom_config: bool = Field(default=False, sa_column_kwargs={"nullable": False, "server_default": "false"})
    name: str = Field(sa_column_kwargs={"nullable": False})
    options: dict[str, Any] = Field(default_factory=dict, sa_type=JSONB, sa_column_kwargs={"nullable": False})
    config: dict[str, Any] | None = Field(default=None, sa_type=JSONB, nullable=True)

    @classmethod
    def from_entry(cls, entry: Any, position: int):
        """Build a row from a `MCPServerDetails` (or a dict that validates as one)."""
        data = _remove_null_bytes(_entry_model(entry).model_dump())
        return cls(
            position=position,
            name=data["name"],
            enabled=data["enabled"],
            use_custom_config=data["use_custom_config"],
            mcp_config_id=data["mcp_config_id"],
            config=data["config"] or None,
            options={key: value for key, value in data.items() if key not in DEDICATED_KEYS},
        )

    def to_entry(self) -> MCPServerDetails:
        """Rebuild the entry as options || dedicated columns || config, validated."""
        from codemie.rest_api.models.assistant import MCPServerDetails

        return MCPServerDetails.model_validate(
            {
                **(self.options or {}),
                "name": self.name,
                "enabled": self.enabled,
                "use_custom_config": self.use_custom_config,
                "mcp_config_id": self.mcp_config_id,
                "config": self.config,
            }
        )


class AssistantMcpServer(McpServerRowBase, table=True):
    __tablename__ = "assistant_mcp_servers"
    # A save that loses a race finds its loaded rows already replaced by the winner (see `mcp_rows`): the
    # orphan DELETE then matches nothing, which is expected, not a warning.
    __mapper_args__ = {"confirm_deleted_rows": False}
    __table_args__ = (
        Index("ix_assistant_mcp_servers_mcp_config_id", "mcp_config_id"),
        Index("ix_assistant_mcp_servers_assistant_id_position", "assistant_id", "position"),
    )

    assistant_id: str | None = Field(
        default=None,
        sa_column=Column(String, ForeignKey("assistants.id", ondelete="CASCADE"), nullable=False),
    )


class WorkflowMcpServer(SQLModel, table=True):
    """Projection of the MCP servers used by a workflow's assistants and tools (EPMCDME-16640).

    Not a copy of the entry: only what the delete rule and usage lookups need. The workflow config stays
    the source of truth; rows are rebuilt from it on save.
    """

    __tablename__ = "workflow_mcp_servers"
    __table_args__ = (
        Index("ix_workflow_mcp_servers_mcp_config_id", "mcp_config_id"),
        Index("ix_workflow_mcp_servers_workflow_id", "workflow_id"),
    )

    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True, max_length=36)
    workflow_id: str = Field(sa_column=Column(String, ForeignKey("workflows.id", ondelete="CASCADE"), nullable=False))
    node_kind: str = Field(sa_column_kwargs={"nullable": False})  # "assistant" | "tool"
    node_id: str | None = Field(default=None, nullable=True)
    position: int = Field(sa_column_kwargs={"nullable": False})
    mcp_config_id: str | None = Field(default=None, foreign_key="mcp_configs.id", ondelete="RESTRICT", nullable=True)
    enabled: bool = Field(default=True, sa_column_kwargs={"nullable": False, "server_default": "true"})
    use_custom_config: bool = Field(default=False, sa_column_kwargs={"nullable": False, "server_default": "false"})


class SkillMcpServer(McpServerRowBase, table=True):
    __tablename__ = "skill_mcp_servers"
    __mapper_args__ = {"confirm_deleted_rows": False}  # see AssistantMcpServer
    __table_args__ = (
        Index("ix_skill_mcp_servers_mcp_config_id", "mcp_config_id"),
        Index("ix_skill_mcp_servers_skill_id_position", "skill_id", "position"),
    )

    skill_id: str | None = Field(
        default=None,
        sa_column=Column(String, ForeignKey("skills.id", ondelete="CASCADE"), nullable=False),
    )
