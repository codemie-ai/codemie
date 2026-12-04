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

"""
Database and API models for the built-in toolkit governance policy.

Stores an opt-in, admin/maintainer-writable approved-list of built-in
toolkits and tools. This module defines the contract only: persistence,
read-through resolution and save-/run-time enforcement live in
``codemie.service.toolkit_governance_service``.
"""

from __future__ import annotations

from pydantic import BaseModel
from sqlmodel import Field as SQLField, Column

from codemie.rest_api.models.base import BaseModelWithSQLSupport, PydanticListType


class ToolkitPolicyEntry(BaseModel):
    """One governed toolkit within the stored policy."""

    toolkit: str
    tools: list[str] | None = None  # None = every tool of this toolkit is approved


class ToolkitGovernancePolicy(BaseModel):
    """The wire-level contract: the full approved-list policy."""

    approved_toolkits: list[ToolkitPolicyEntry] = []


class ToolkitGovernancePolicyRecord(BaseModelWithSQLSupport, table=True):
    """Single-row platform-wide store for the approved toolkit/tool policy."""

    __tablename__ = "toolkit_governance_policy"

    approved_toolkits: list[ToolkitPolicyEntry] = SQLField(
        default_factory=list,
        sa_column=Column("approved_toolkits", PydanticListType(ToolkitPolicyEntry)),
        description="Approved built-in toolkits/tools; empty list means every built-in "
        "toolkit/tool is allowed (no restriction).",
    )
    updated_by: str = SQLField(description="User id of the admin/maintainer who last wrote this row")
