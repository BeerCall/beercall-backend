"""add capture trophies and beer call job reject reason

Revision ID: c4a9b3e7d210
Revises: 6a3d8f21c7b0
Create Date: 2026-12-06

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4a9b3e7d210'
down_revision: Union[str, Sequence[str], None] = '6a3d8f21c7b0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Trophées gagnés par la capture et raison de refus du job."""
    op.add_column(
        'user_bar_captures',
        sa.Column(
            'trophies_awarded',
            sa.Integer(),
            server_default=sa.text('0'),
            nullable=False,
        ),
    )
    op.add_column(
        'beer_call_jobs',
        sa.Column('reject_reason', sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    """Retire les deux colonnes additives."""
    op.drop_column('beer_call_jobs', 'reject_reason')
    op.drop_column('user_bar_captures', 'trophies_awarded')
