"""add conversation_starters to workflows

Revision ID: c7d8e9f0a1b2
Revises: 8b1d5e6f2a90
Create Date: 2026-11-20 00:00:00.000000

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

# revision identifiers, used by Alembic.
revision: str = "c7d8e9f0a1b2"
down_revision: Union[str, Sequence[str], None] = "8b1d5e6f2a90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add conversation_starters column to workflows table."""
    op.add_column(
        "workflows",
        sa.Column("conversation_starters", JSONB, nullable=True, server_default=sa.text("'[]'::jsonb")),
    )
    op.execute("UPDATE workflows SET conversation_starters = '[]'::jsonb WHERE conversation_starters IS NULL")


def downgrade() -> None:
    """Remove conversation_starters column from workflows table."""
    op.drop_column("workflows", "conversation_starters")
