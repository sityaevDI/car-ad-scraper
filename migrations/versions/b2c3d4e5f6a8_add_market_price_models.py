"""add market price models and removed comparables

Revision ID: b2c3d4e5f6a8
Revises: a1b2c3d4e5f7
Create Date: 2026-12-18 00:00:00.000000

Two changes to the market estimate, which today covers under 1% of active listings because most
segments hold a single car:

- recently removed listings count as comparables (lower weight): three new market_configs
  columns, plus a partial index on removed rows mirroring ix_listings_active_segment so the
  every-minute recompute doesn't fall back to scanning the whole listings table;
- a per (source, make, model) price curve as the fallback estimate: market_price_models,
  rewritten by the daily refit cron.

The index is built CONCURRENTLY so the deploy does not block scraper writes to listings.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b2c3d4e5f6a8'
down_revision: Union[str, Sequence[str], None] = 'a1b2c3d4e5f7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'market_configs',
        sa.Column('removed_comparables_days', sa.Integer(), nullable=False, server_default='90'),
    )
    op.add_column(
        'market_configs',
        sa.Column('removed_comparable_weight', sa.Float(), nullable=False, server_default='0.5'),
    )
    op.add_column(
        'market_configs',
        sa.Column('model_min_sample_size', sa.Integer(), nullable=False, server_default='30'),
    )
    op.create_table(
        'market_price_models',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('source_id', sa.Uuid(), nullable=False),
        sa.Column('make', sa.String(length=64), nullable=False),
        sa.Column('model', sa.String(length=128), nullable=False),
        sa.Column('computed_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('algorithm_version', sa.String(length=16), nullable=False),
        sa.Column('sample_size', sa.Integer(), nullable=False),
        sa.Column('fitted_sample_size', sa.Integer(), nullable=False),
        sa.Column('params', sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_market_price_models')),
        sa.UniqueConstraint('source_id', 'make', 'model', name='uq_market_price_models_source_make_model'),
    )

    # CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
    with op.get_context().autocommit_block():
        op.create_index(
            'ix_listings_removed_segment',
            'listings',
            ['source_id', 'production_year', 'fuel_type', 'transmission', 'body_type', 'mileage_km'],
            unique=False,
            postgresql_where="status = 'REMOVED'",
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            'ix_listings_removed_segment',
            table_name='listings',
            postgresql_concurrently=True,
            if_exists=True,
        )
    op.drop_table('market_price_models')
    op.drop_column('market_configs', 'model_min_sample_size')
    op.drop_column('market_configs', 'removed_comparable_weight')
    op.drop_column('market_configs', 'removed_comparables_days')
