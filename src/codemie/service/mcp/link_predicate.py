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

"""The SQL definitions of the two MCP row rules (EPMCDME-16490).

- `uses_catalogue_clause`: the row uses a catalogue entry, custom copies included. Counts, the
  `mcp_config_ids` filter, the usage sort and the delete guard use it.
- `link_clause`: the row must be valid in the catalogue, so custom copies are excluded.

Their Python twins are `uses_catalogue_entry` and `is_link` in `service/mcp/access_control.py`.
"""

import sqlalchemy as sa
from sqlalchemy.orm import Session


def uses_catalogue_clause(row_cls) -> sa.ColumnElement[bool]:
    """Rows that use a catalogue entry: enabled and carrying a catalogue id, custom copies included.

    A custom copy runs from its own configuration, but its sign-in is read from the catalogue entry.
    `row_cls` is `AssistantMcpServer`, `SkillMcpServer` or `WorkflowMcpServer`. SQL twin of
    `codemie.service.mcp.access_control.uses_catalogue_entry`; keep the two in step (truth-table test).
    """
    return sa.and_(row_cls.enabled.is_(True), row_cls.mcp_config_id.is_not(None))


def link_clause(row_cls) -> sa.ColumnElement[bool]:
    """Rows that link to a catalogue entry: `uses_catalogue_clause` without custom copies.

    SQL twin of `codemie.service.mcp.access_control.is_link`; keep the two in step (truth-table test).
    Not for counting who uses an entry: use `uses_catalogue_clause` for that.
    """
    return sa.and_(uses_catalogue_clause(row_cls), sa.not_(row_cls.use_custom_config))


def count_assets_using_config(session: Session, row_cls, asset_id_column, config_ids: list[str]) -> dict[str, int]:
    """Distinct assets using each given config, over all assets, in one grouped query on the row table.

    "Using" is `uses_catalogue_clause`. The row table alone is enough: its FK guarantees the asset exists.
    Every requested id is in the result (0 when nothing uses it). Viewer visibility is not applied; callers
    gate who may see the counts.
    """
    if not config_ids:
        return {}
    query = (
        sa.select(row_cls.mcp_config_id, sa.func.count(sa.distinct(asset_id_column)))
        .where(row_cls.mcp_config_id.in_(config_ids), uses_catalogue_clause(row_cls))
        .group_by(row_cls.mcp_config_id)
    )
    counts = dict.fromkeys(config_ids, 0)
    for config_id, count in session.execute(query).all():
        counts[config_id] = count
    return counts
