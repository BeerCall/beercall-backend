"""merge schema drift with reactions B C

Revision ID: 5455da347d37
Revises: e14476b3707e, 4c2f70b3588c
Create Date: 2026-12-04 17:48:06.177119

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '5455da347d37'
down_revision: Union[str, Sequence[str], None] = ('e14476b3707e', '4c2f70b3588c')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    pass


def downgrade() -> None:
    """Downgrade schema."""
    pass
