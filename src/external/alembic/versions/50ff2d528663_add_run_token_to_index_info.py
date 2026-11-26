"""add_run_token_to_index_info

Revision ID: 50ff2d528663
Revises: 40ad17194c0d
Create Date: 2026-11-18 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '50ff2d528663'
down_revision: Union[str, None] = '40ad17194c0d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add run_token and fetch_started_at to index_info for guarded SharePoint fetch writes."""
    op.add_column('index_info', sa.Column('run_token', sa.String(), nullable=True))
    op.add_column('index_info', sa.Column('fetch_started_at', sa.TIMESTAMP(timezone=False), nullable=True))


def downgrade() -> None:
    """Remove run_token and fetch_started_at from index_info."""
    op.drop_column('index_info', 'fetch_started_at')
    op.drop_column('index_info', 'run_token')
