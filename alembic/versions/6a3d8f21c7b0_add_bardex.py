"""add bardex bars and user bar captures

Revision ID: 6a3d8f21c7b0
Revises: b49b5f702568
Create Date: 2026-12-05

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6a3d8f21c7b0'
down_revision: Union[str, Sequence[str], None] = 'b49b5f702568'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Crée les tables Bardex et les colonnes bar_id des flux existants."""
    op.create_table(
        'bars',
        sa.Column('id', sa.String(length=96), nullable=False),
        sa.Column('city', sa.String(length=64), nullable=False),
        sa.Column('dex_num', sa.String(length=16), nullable=False),
        sa.Column('name', sa.String(length=160), nullable=False),
        sa.Column('address', sa.String(length=255), nullable=True),
        sa.Column('district', sa.String(length=80), nullable=True),
        sa.Column('type', sa.String(length=64), nullable=False),
        sa.Column('icon', sa.String(length=16), nullable=False),
        sa.Column('rarity', sa.String(length=16), nullable=False),
        sa.Column('rarity_label', sa.String(length=32), nullable=False),
        sa.Column('gradient', sa.String(length=32), nullable=False),
        sa.Column('reward_pills', sa.Integer(), nullable=False),
        sa.Column('concept_title', sa.String(length=160), nullable=True),
        sa.Column('flavor_text', sa.Text(), nullable=True),
        sa.Column('artwork_path', sa.String(length=255), nullable=True),
        sa.Column('thumb_path', sa.String(length=255), nullable=True),
        sa.Column('latitude', sa.Float(), nullable=False),
        sa.Column('longitude', sa.Float(), nullable=False),
        sa.Column('active', sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "rarity IN ('common', 'rare', 'epic', 'legendary')",
            name='ck_bars_rarity',
        ),
        sa.CheckConstraint('reward_pills >= 0', name='ck_bars_reward_pills'),
        sa.CheckConstraint(
            'latitude >= -90 AND latitude <= 90', name='ck_bars_latitude'
        ),
        sa.CheckConstraint(
            'longitude >= -180 AND longitude <= 180', name='ck_bars_longitude'
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('city', 'dex_num', name='uq_bars_city_dex_num'),
    )
    op.create_index(op.f('ix_bars_id'), 'bars', ['id'], unique=False)
    op.create_index('ix_bars_city_active', 'bars', ['city', 'active'], unique=False)

    op.add_column(
        'aperos',
        sa.Column('bar_id', sa.String(length=96), nullable=True),
    )
    op.create_foreign_key(
        'fk_aperos_bar_id_bars',
        'aperos',
        'bars',
        ['bar_id'],
        ['id'],
        ondelete='RESTRICT',
    )
    op.create_index(op.f('ix_aperos_bar_id'), 'aperos', ['bar_id'], unique=False)

    op.add_column(
        'beer_call_jobs',
        sa.Column('bar_id', sa.String(length=96), nullable=True),
    )
    op.create_foreign_key(
        'fk_beer_call_jobs_bar_id_bars',
        'beer_call_jobs',
        'bars',
        ['bar_id'],
        ['id'],
        ondelete='RESTRICT',
    )

    op.create_table(
        'user_bar_captures',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('bar_id', sa.String(length=96), nullable=False),
        sa.Column('apero_id', sa.Integer(), nullable=True),
        sa.Column('captured_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('reward_pills_awarded', sa.Integer(), nullable=False),
        sa.Column('revealed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['bar_id'], ['bars.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['apero_id'], ['aperos.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('user_id', 'bar_id', name='uq_user_bar_capture'),
    )
    op.create_index(op.f('ix_user_bar_captures_id'), 'user_bar_captures', ['id'], unique=False)
    op.create_index(op.f('ix_user_bar_captures_user_id'), 'user_bar_captures', ['user_id'], unique=False)
    op.create_index(op.f('ix_user_bar_captures_apero_id'), 'user_bar_captures', ['apero_id'], unique=False)
    op.create_index(
        'ix_user_bar_captures_pending',
        'user_bar_captures',
        ['user_id'],
        unique=False,
        postgresql_where=sa.text('revealed_at IS NULL'),
    )


def downgrade() -> None:
    """Retire les tables Bardex et les colonnes bar_id (perte des captures)."""
    op.drop_index('ix_user_bar_captures_pending', table_name='user_bar_captures')
    op.drop_index(op.f('ix_user_bar_captures_apero_id'), table_name='user_bar_captures')
    op.drop_index(op.f('ix_user_bar_captures_user_id'), table_name='user_bar_captures')
    op.drop_index(op.f('ix_user_bar_captures_id'), table_name='user_bar_captures')
    op.drop_table('user_bar_captures')

    op.drop_constraint(
        'fk_beer_call_jobs_bar_id_bars',
        'beer_call_jobs',
        type_='foreignkey',
    )
    op.drop_column('beer_call_jobs', 'bar_id')

    op.drop_index(op.f('ix_aperos_bar_id'), table_name='aperos')
    op.drop_constraint('fk_aperos_bar_id_bars', 'aperos', type_='foreignkey')
    op.drop_column('aperos', 'bar_id')

    op.drop_index('ix_bars_city_active', table_name='bars')
    op.drop_index(op.f('ix_bars_id'), table_name='bars')
    op.drop_table('bars')
