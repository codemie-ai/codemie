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

"""Append-only E7 audit table of the integration gateway: one row per decide answer. No foreign key to users."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Column, DateTime, Index, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

AUDIT_TABLE = "integration_gateway_audit"


class IntegrationGatewayAudit(SQLModel, table=True):
    __tablename__ = AUDIT_TABLE
    # The age-based purge reads one lane's rows by time.
    __table_args__ = (Index("ix_integration_gateway_audit_lane_time", "lane", "time"),)

    id: str = Field(primary_key=True)
    time: datetime = Field(sa_column=Column("time", DateTime(timezone=True), nullable=False, index=True))
    source: str
    decision: str
    reason: str | None = Field(default=None)
    caller_kind: str | None = Field(default=None)
    caller_iss: str | None = Field(default=None)
    caller_sub: str | None = Field(default=None)
    user_id: str | None = Field(default=None)
    project: str | None = Field(default=None)
    caller_attributes: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column("caller_attributes", JSONB, nullable=False, server_default=text("'{}'")),
    )
    method: str | None = Field(default=None)
    url: str | None = Field(default=None)
    route: str | None = Field(default=None)
    request_id: str | None = Field(default=None)
    trace_id: str | None = Field(default=None)
    approval_id: str | None = Field(default=None)
    credential_id: str | None = Field(default=None)
    credential_fp: str | None = Field(default=None)
    tool_call_id: str | None = Field(default=None)
    # `integration` or `fast` (`lanes.LaneName`); each lane's rows have a retention of their own.
    lane: str = Field(
        default="integration",
        sa_column=Column("lane", Text, nullable=False, server_default=text("'integration'")),
    )
