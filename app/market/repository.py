"""Persistence for market segments: the dirty-segment queue, price snapshots, comparable listings
within a segment, per-model price curves, and equipment weights.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.market.segment import SegmentCriteria, bucket_engine_volume_cc
from app.models.listing import Listing, ListingStatus
from app.models.market import MarketDirtySegment, MarketEquipmentWeight, MarketPriceModel, MarketPriceSnapshot


class MarketRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def mark_dirty(self, criteria: SegmentCriteria) -> None:
        """Idempotent — a segment already dirty stays dirty with its original marked_at, no error
        on a duplicate mark (many listings in the same segment can each trigger this in one scrape
        run; see app/scraping/pipeline.py).
        """
        segment_key = criteria.key()
        existing = await self.session.get(MarketDirtySegment, segment_key)
        if existing is None:
            self.session.add(
                MarketDirtySegment(
                    segment_key=segment_key, marked_at=datetime.now(timezone.utc), **criteria.as_columns()
                )
            )

    async def pop_due_dirty(self, batch_size: int) -> list[MarketDirtySegment]:
        """Claims up to `batch_size` dirty segments (oldest-marked first) and removes them from
        the queue. Not FOR-UPDATE-SKIP-LOCKED — a single worker process runs the recompute cron
        today (app/scraping/worker.py), so there's no concurrent claimant to skip past yet; revisit
        if a second worker process is ever added.
        """
        stmt = select(MarketDirtySegment).order_by(MarketDirtySegment.marked_at).limit(batch_size)
        rows = list((await self.session.execute(stmt)).scalars().all())
        if rows:
            keys = [row.segment_key for row in rows]
            await self.session.execute(delete(MarketDirtySegment).where(MarketDirtySegment.segment_key.in_(keys)))
        return rows

    async def get_comparables_for_segment(
        self, criteria: SegmentCriteria, *, mileage_bucket_km: int, removed_since: datetime | None = None
    ) -> tuple[list[Listing], list[Listing]]:
        """The comparable group itself: (active, recently removed) listings whose own segment
        criteria match. `criteria.mileage_bucket` is a floor (see segment.py::bucket_mileage_km),
        so the matching range is `[mileage_bucket, mileage_bucket + mileage_bucket_km)` under the
        *current* mileage_bucket_km config — passed in by the caller (service.py, which already
        has MarketConfig loaded) rather than re-read here.

        Removed listings count only when last seen at or after `removed_since` (None: none at
        all). Two queries, not one OR'd query, so each side stays on its own partial index
        (ix_listings_active_segment / ix_listings_removed_segment) instead of falling back to a
        full scan of listings — the recompute cron runs this every minute.

        make/model and engine_volume_bucket are filtered in Python, not SQL: SQLite's built-in
        `lower()` is ASCII-only (it leaves "Škoda" as "Škoda", not "škoda"), unlike Postgres's
        locale-aware `lower()` — comparing a SQL-side `func.lower(Listing.make)` against
        `criteria.make` (already lowercased in Python by segment.py) would silently disagree
        between the sqlite test DB and Postgres prod. Filtering make/model with the same Python
        `.lower()` on both sides sidesteps the dialect difference entirely. engine_volume_bucket
        has no natural SQL range test as clean as mileage's, so it's filtered the same way.
        """
        segment_filter = (
            Listing.source_id == criteria.source_id,
            Listing.production_year == criteria.production_year,
            Listing.fuel_type == criteria.fuel_type,
            Listing.transmission == criteria.transmission,
            Listing.body_type == criteria.body_type,
            Listing.mileage_km >= criteria.mileage_bucket,
            Listing.mileage_km < criteria.mileage_bucket + mileage_bucket_km,
        )
        active = (
            (await self.session.execute(select(Listing).where(Listing.status == ListingStatus.ACTIVE, *segment_filter)))
            .scalars()
            .all()
        )
        removed: list[Listing] = []
        if removed_since is not None:
            stmt = select(Listing).where(
                Listing.status == ListingStatus.REMOVED, Listing.last_seen_at >= removed_since, *segment_filter
            )
            removed = list((await self.session.execute(stmt)).scalars().all())

        def matches(listing: Listing) -> bool:
            return (
                listing.make.lower() == criteria.make
                and listing.model.lower() == criteria.model
                and bucket_engine_volume_cc(listing.engine_volume_cc) == criteria.engine_volume_bucket
            )

        return [listing for listing in active if matches(listing)], [listing for listing in removed if matches(listing)]

    async def write_snapshot(self, snapshot: MarketPriceSnapshot) -> None:
        self.session.add(snapshot)

    async def get_latest_snapshot(self, segment_key: str) -> MarketPriceSnapshot | None:
        stmt = (
            select(MarketPriceSnapshot)
            .where(MarketPriceSnapshot.segment_key == segment_key)
            .order_by(MarketPriceSnapshot.computed_at.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def get_latest_snapshots(self, segment_keys: list[str]) -> dict[str, MarketPriceSnapshot]:
        """One query for a page of search results instead of N+1 — see
        app/market/service.py::get_price_scores.
        """
        if not segment_keys:
            return {}
        row_number = (
            func.row_number()
            .over(partition_by=MarketPriceSnapshot.segment_key, order_by=MarketPriceSnapshot.computed_at.desc())
            .label("rn")
        )
        subq = (
            select(MarketPriceSnapshot, row_number).where(MarketPriceSnapshot.segment_key.in_(segment_keys)).subquery()
        )
        snapshot_alias = aliased(MarketPriceSnapshot, subq)
        stmt = select(snapshot_alias).where(subq.c.rn == 1)
        rows = (await self.session.execute(stmt)).scalars().all()
        return {row.segment_key: row for row in rows}

    async def get_price_models(self, listings: list[Listing]) -> dict[tuple[uuid.UUID, str, str], MarketPriceModel]:
        """Price models for the (source, make, model) of each listing, keyed by that triple with
        make/model lowercased in Python (same reason as get_comparables_for_segment). Filters by
        source/make/model value sets and picks exact triples in Python — a handful of rows for
        a page of results, and no row-value IN needed.
        """
        if not listings:
            return {}
        wanted = {(listing.source_id, listing.make.lower(), listing.model.lower()) for listing in listings}
        stmt = select(MarketPriceModel).where(
            MarketPriceModel.source_id.in_({key[0] for key in wanted}),
            MarketPriceModel.make.in_({key[1] for key in wanted}),
            MarketPriceModel.model.in_({key[2] for key in wanted}),
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return {
            (row.source_id, row.make, row.model): row for row in rows if (row.source_id, row.make, row.model) in wanted
        }

    async def get_price_model_rows(self, *, removed_since: datetime | None):
        """Columns for the daily price-model refit (service.py::fit_price_models): every active
        listing plus, when `removed_since` is set, listings removed since then. Column select, not
        ORM objects — this reads most of the table once a day, so it stays cheap on memory the
        same way app/market/removal_stats.py does.
        """
        condition = Listing.status == ListingStatus.ACTIVE
        if removed_since is not None:
            condition = or_(
                condition, (Listing.status == ListingStatus.REMOVED) & (Listing.last_seen_at >= removed_since)
            )
        stmt = select(
            Listing.source_id,
            Listing.make,
            Listing.model,
            Listing.production_year,
            Listing.mileage_km,
            Listing.price,
            Listing.fuel_type,
            Listing.transmission,
            Listing.status,
        ).where(condition)
        return (await self.session.execute(stmt)).all()

    async def replace_price_models(self, models: list[MarketPriceModel]) -> None:
        """The daily refit rewrites the whole table — only the current curve is ever read."""
        await self.session.execute(delete(MarketPriceModel))
        self.session.add_all(models)

    async def get_equipment_weights(self) -> dict[str, float]:
        rows = (await self.session.execute(select(MarketEquipmentWeight))).scalars().all()
        return {row.equipment_slug: row.adjustment_pct for row in rows}
