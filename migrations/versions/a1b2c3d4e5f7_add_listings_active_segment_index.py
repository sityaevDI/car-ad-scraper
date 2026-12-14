"""add partial index on listings for market segment recompute

Revision ID: a1b2c3d4e5f7
Revises: c9d0e1f2a3b4
Create Date: 2026-12-11 00:00:00.000000

The market recompute cron (app/scraping/scheduler.py::recompute_dirty_market_segments) runs
every minute and, for each dirty segment, MarketRepository.get_active_listings_for_segment
filters active listings by source, year, fuel, transmission, body type and a mileage range.
None of those columns were indexed, so every segment recompute was a sequential scan of the
whole listings table (~1.5M seq scans so far, ~64% table cache hit ratio in prod). This partial
index covers exactly that filter, mileage last because it is the only range condition.

Built CONCURRENTLY so the deploy does not block scraper writes to listings.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a1b2c3d4e5f7'
down_revision: Union[str, Sequence[str], None] = 'c9d0e1f2a3b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # CREATE INDEX CONCURRENTLY cannot run inside a transaction block.
    with op.get_context().autocommit_block():
        op.create_index(
            'ix_listings_active_segment',
            'listings',
            ['source_id', 'production_year', 'fuel_type', 'transmission', 'body_type', 'mileage_km'],
            unique=False,
            postgresql_where="status = 'ACTIVE'",
            postgresql_concurrently=True,
            if_not_exists=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            'ix_listings_active_segment',
            table_name='listings',
            postgresql_concurrently=True,
            if_exists=True,
        )
