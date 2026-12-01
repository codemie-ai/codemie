"""add_workflow_mcp_servers

Revision ID: c3a9f1e5b7d2
Revises: 0ca7253bbad6
Create Date: 2026-11-10 00:00:00.000000

EPMCDME-16640: `workflow_mcp_servers` projects the MCP servers used by a workflow's assistants and
tools (one row per entry, FK to `mcp_configs` with RESTRICT), so the catalogue delete rule and usage
lookups can query by `mcp_config_id`. The workflow YAML/JSON stays the source of truth.

Upgrade creates the table and indexes, then backfills in `workflows.id` keyset batches: per batch the
rows are rebuilt with the same pure rule used on save (`rebuild_workflow_rows`), the workflow's rows are
deleted and the new ones inserted, so a re-run does not duplicate. Workflows whose JSON is malformed
give no rows and are counted in the log. Historic revisions are not touched; `assistant_id`
references are never followed.

Downgrade drops the table.

Order: this revision runs BEFORE `e4c1a7b9d2f6`. Alembic runs all pending revisions of this repository in one
transaction, so the `ACCESS EXCLUSIVE` locks of the column drops in `e4c1a7b9d2f6` are held until commit; with
that revision last they are held only for the commit, not through this backfill.
"""

import json
import logging
import uuid

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = 'c3a9f1e5b7d2'
down_revision = '0ca7253bbad6'
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.workflow_mcp_servers")


# --- The row rule, frozen -------------------------------------------------------------------------------------
# A copy of `service/mcp/access_control.rebuild_workflow_rows` as it was when this revision was written. A
# migration must not import the live rule: the first later change to it (or to `workflow_mcp_servers`) would
# break an upgrade from an empty database. Do not edit this to follow the application code.


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _entry_row(kind, node_id, position, entry, existing_ids):
    if entry is None:
        return None
    enabled = _get(entry, 'enabled', True) is not False
    custom = bool(_get(entry, 'use_custom_config', False))
    config_id = _get(entry, 'mcp_config_id')
    config_id = config_id if isinstance(config_id, str) and config_id else None  # raw JSON may hold anything
    # A custom copy whose config is gone keeps its entry without the id; any other entry (link or disabled)
    # whose config is gone is dropped. An entry without an id is kept.
    keep_without_id = False
    if config_id and config_id not in existing_ids:
        if not custom:
            return None
        keep_without_id = True
    return {
        'node_kind': kind,
        'node_id': node_id,
        'position': position,
        'mcp_config_id': None if keep_without_id else config_id,
        'enabled': enabled,
        'use_custom_config': custom,
    }


def rebuild_workflow_rows(assistants, tools, existing_config_ids):
    """Projection rows for `assistants[].mcp_servers[]` and `tools[].mcp_server`; non-list input gives none."""
    rows = []
    for node in assistants if isinstance(assistants, list) else []:
        servers = _get(node, 'mcp_servers')
        node_id = _get(node, 'id') or None
        for position, entry in enumerate(servers if isinstance(servers, list) else []):
            row = _entry_row('assistant', node_id, position, entry, existing_config_ids)
            if row:
                rows.append(row)
    for node in tools if isinstance(tools, list) else []:
        row = _entry_row('tool', _get(node, 'id') or None, 0, _get(node, 'mcp_server'), existing_config_ids)
        if row:
            rows.append(row)
    return rows


BATCH_SIZE = 200


def create_table() -> None:
    op.create_table(
        'workflow_mcp_servers',
        sa.Column('id', sa.String(length=36), nullable=False),
        sa.Column('workflow_id', sa.String(), nullable=False),
        sa.Column('node_kind', sa.String(), nullable=False),
        sa.Column('node_id', sa.String(), nullable=True),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('mcp_config_id', sa.String(), nullable=True),
        sa.Column('enabled', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('use_custom_config', sa.Boolean(), server_default='false', nullable=False),
        sa.ForeignKeyConstraint(['workflow_id'], ['workflows.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['mcp_config_id'], ['mcp_configs.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_workflow_mcp_servers_mcp_config_id', 'workflow_mcp_servers', ['mcp_config_id'])
    op.create_index('ix_workflow_mcp_servers_workflow_id', 'workflow_mcp_servers', ['workflow_id'])


def _as_json(value):
    """JSONB comes back parsed; tolerate a JSON string."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _candidate_ids(assistants, tools) -> set:
    """String config ids named by raw assistants/tools JSON; anything else is ignored."""
    ids = set()
    entries = []
    for node in assistants if isinstance(assistants, list) else []:
        servers = node.get('mcp_servers') if isinstance(node, dict) else None
        entries.extend(servers if isinstance(servers, list) else [])
    for node in tools if isinstance(tools, list) else []:
        entries.append(node.get('mcp_server') if isinstance(node, dict) else None)
    for entry in entries:
        config_id = entry.get('mcp_config_id') if isinstance(entry, dict) else None
        if isinstance(config_id, str) and config_id:
            ids.add(config_id)
    return ids


def backfill_rows() -> None:
    bind = op.get_bind()
    rows_table = sa.table(
        'workflow_mcp_servers',
        sa.column('id', sa.String),
        sa.column('workflow_id', sa.String),
        sa.column('node_kind', sa.String),
        sa.column('node_id', sa.String),
        sa.column('position', sa.Integer),
        sa.column('mcp_config_id', sa.String),
        sa.column('enabled', sa.Boolean),
        sa.column('use_custom_config', sa.Boolean),
    )
    last_id, workflows, inserted, malformed = '', 0, 0, 0
    while True:
        batch = bind.execute(
            sa.text("SELECT id, assistants, tools FROM workflows WHERE id > :last ORDER BY id LIMIT :n FOR UPDATE"),
            {"last": last_id, "n": BATCH_SIZE},
        ).all()
        if not batch:
            break
        last_id = batch[-1][0]
        # Lock order: workflow rows first (FOR UPDATE above), then only the batch's catalogue ids, sorted, FOR KEY SHARE.
        batch_parsed = [(wid, _as_json(a), _as_json(t)) for wid, a, t in batch]
        wanted = sorted({c for _, a, t in batch_parsed for c in _candidate_ids(a, t)})
        existing = (
            set(
                bind.execute(
                    sa.text("SELECT id FROM mcp_configs WHERE id = ANY(:ids) ORDER BY id FOR KEY SHARE"),
                    {"ids": wanted},
                )
                .scalars()
                .all()
            )
            if wanted
            else set()
        )
        bind.execute(
            sa.text("DELETE FROM workflow_mcp_servers WHERE workflow_id = ANY(:ids)"),
            {"ids": [r[0] for r in batch]},
        )
        values = []
        for workflow_id, assistants, tools in batch_parsed:
            if not isinstance(assistants, (list, type(None))) or not isinstance(tools, (list, type(None))):
                malformed += 1
            for row in rebuild_workflow_rows(assistants, tools, existing):
                values.append({'id': str(uuid.uuid4()), 'workflow_id': workflow_id, **row})
        if values:
            bind.execute(sa.insert(rows_table), values)
        workflows += len(batch)
        inserted += len(values)
    logger.warning(
        "workflow_mcp_servers backfill: workflows=%d rows_inserted=%d malformed_skipped=%d",
        workflows,
        inserted,
        malformed,
    )


def upgrade() -> None:
    create_table()
    backfill_rows()


def downgrade() -> None:
    op.drop_index('ix_workflow_mcp_servers_workflow_id', table_name='workflow_mcp_servers')
    op.drop_index('ix_workflow_mcp_servers_mcp_config_id', table_name='workflow_mcp_servers')
    op.drop_table('workflow_mcp_servers')
