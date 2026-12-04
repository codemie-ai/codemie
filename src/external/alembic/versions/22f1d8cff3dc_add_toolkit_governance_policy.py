"""add toolkit governance policy

Revision ID: 22f1d8cff3dc
Revises: b8e41d7a3c59
Create Date: 2026-09-21 00:00:00.000000

toolkit_governance_policy has no natural per-row scoping column (it is a genuine
whole-table singleton, unlike the per-project ms_teams singleton tables), so this also
backs the application-level select-then-insert-or-update in _persist() with a DB-level
unique index on a constant expression: at most one row can ever exist, so two concurrent
PUTs racing to insert the first row cannot both succeed and leave the table with
duplicate, non-deterministically-read rows.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel

from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = '22f1d8cff3dc'
down_revision: Union[str, None] = 'b8e41d7a3c59'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'toolkit_governance_policy',
        sa.Column('id', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.Column('date', sa.DateTime(), nullable=True),
        sa.Column('update_date', sa.DateTime(), nullable=True),
        sa.Column('approved_toolkits', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('updated_by', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.execute("CREATE UNIQUE INDEX uix_toolkit_governance_policy_singleton " "ON toolkit_governance_policy ((true))")


def downgrade() -> None:
    """Downgrade schema."""
    op.execute("DROP INDEX uix_toolkit_governance_policy_singleton")
    op.drop_table('toolkit_governance_policy')
