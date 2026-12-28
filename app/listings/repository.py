import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.follow import Follow
from app.models.listing import Listing, ListingStatus
from app.models.snapshot import ListingSnapshot
from app.sources.base import SourceListing


def _description_hash(raw: dict) -> str | None:
    description = raw.get("description")
    if not description:
        return None
    return hashlib.sha256(description.encode("utf-8")).hexdigest()


class ListingRepository:
    """Owns Listing/ListingSnapshot persistence. Upserts by (source_id, external_id); always
    appends a new snapshot instead of overwriting history — see
    docs/adr/17_AGENT_INSTRUCTIONS.md "Never overwrite historical snapshots".
    """

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_id(self, listing_id: uuid.UUID) -> Listing | None:
        return await self.session.get(Listing, listing_id)

    async def get_history(self, listing_id: uuid.UUID) -> list[ListingSnapshot]:
        result = await self.session.execute(
            select(ListingSnapshot)
            .where(ListingSnapshot.listing_id == listing_id)
            .order_by(ListingSnapshot.captured_at.asc())
        )
        return list(result.scalars().all())

    async def _find_existing(self, source_id: uuid.UUID, external_id: str) -> Listing | None:
        result = await self.session.execute(
            select(Listing).where(Listing.source_id == source_id, Listing.external_id == external_id)
        )
        return result.scalar_one_or_none()

    async def upsert_listing(
        self, source_id: uuid.UUID, data: SourceListing
    ) -> tuple[Listing, bool, bool, int | None]:
        """Insert a new Listing + its first Snapshot, or refresh an existing one and append a new
        Snapshot only if price/mileage/title actually changed. Returns (listing, is_new, changed,
        previous_price) — `changed` is False for an existing listing that was merely re-seen this
        crawl with identical data (always True for a new listing); previous_price is the price
        before this update, only set when the price actually changed (used by
        app/notifications/matching.py to detect drops for #21/#26). `changed` itself is used by
        app/scraping/pipeline.py to keep ScrapeStats.listings_updated meaning "genuinely changed",
        not "re-encountered" (see that module's SAVED_SEARCH_REFRESH re-crawl comment).

        The insert is attempted inside a SAVEPOINT so a concurrent scrape of the same source
        racing us to create the same (source_id, external_id) row only aborts that SAVEPOINT,
        not the whole job's transaction — we then fall back to the update path against the row
        the other job just committed, instead of crashing on uq_listings_source_external_id.
        """
        now = datetime.now(timezone.utc)
        existing = await self._find_existing(source_id, data.external_id)

        if existing is None:
            listing = Listing(
                source_id=source_id,
                external_id=data.external_id,
                canonical_url=data.canonical_url,
                title=data.title,
                make=data.make,
                model=data.model,
                production_year=data.production_year,
                mileage_km=data.mileage_km,
                price=data.price,
                currency=data.currency,
                fuel_type=data.fuel_type,
                transmission=data.transmission,
                body_type=data.body_type,
                engine_volume_cc=data.engine_volume_cc,
                power_hp=data.power_hp,
                seats=data.seats,
                location=data.location,
                seller_type=data.seller_type,
                image_url=data.image_url,
                equipment=data.equipment,
                status=ListingStatus.ACTIVE,
                first_seen_at=now,
                last_seen_at=now,
                last_checked_at=now,
            )
            try:
                async with self.session.begin_nested():
                    self.session.add(listing)
                    await self.session.flush()
            except IntegrityError:
                existing = await self._find_existing(source_id, data.external_id)
                if existing is None:
                    raise
            else:
                self._add_snapshot(listing, data, now)
                return listing, True, True, None

        return self._apply_update(existing, data, now)

    def _apply_update(
        self, existing: Listing, data: SourceListing, now: datetime
    ) -> tuple[Listing, bool, bool, int | None]:
        existing.last_seen_at = now
        existing.last_checked_at = now
        existing.status = ListingStatus.ACTIVE
        existing.image_url = data.image_url

        changed = (
            existing.price != data.price
            or existing.mileage_km != data.mileage_km
            or existing.title != data.title
        )
        previous_price = None
        if changed:
            if existing.price != data.price:
                previous_price = existing.price
            existing.price = data.price
            existing.mileage_km = data.mileage_km
            existing.title = data.title
            self._add_snapshot(existing, data, now)

        return existing, False, changed, previous_price

    def set_equipment(self, listing: Listing, equipment: list[str]) -> None:
        """Called once, right after a new listing is created, with equipment parsed from its
        detail page (search-page results don't carry it) — see app/scraping/pipeline.py.
        """
        listing.equipment = equipment

    def set_interior_material(self, listing: Listing, interior_material: str | None) -> None:
        """Same one-time detail-page backfill as set_equipment, for the same reason (search-page
        results don't reliably carry it) — see app/scraping/pipeline.py's `_enrich_with_detail`.
        """
        listing.interior_material = interior_material

    def set_air_condition(self, listing: Listing, air_condition: str | None) -> None:
        """Same one-time detail-page backfill as set_interior_material — search-page results don't
        carry `airCondition` at all — see app/scraping/pipeline.py's `_enrich_with_detail`.
        """
        listing.air_condition = air_condition

    def set_drive_type(self, listing: Listing, drive_type: str | None) -> None:
        """Same one-time detail-page backfill as set_air_condition — search-page results don't
        reliably carry `drive` — see app/scraping/pipeline.py's `_enrich_with_detail`.
        """
        listing.drive_type = drive_type

    def set_published_at(self, listing: Listing, published_at: datetime | None) -> None:
        """Same one-time detail-page backfill as set_drive_type — only the detail page carries the
        ad's publish date.
        """
        listing.published_at = published_at

    async def mark_missing_as_removed(self, source_id: uuid.UUID, seen_external_ids: set[str]) -> list[Listing]:
        """Mark active listings for a source that were not encountered in the latest crawl as
        removed. Never deletes rows — see docs/adr/17_AGENT_INSTRUCTIONS.md.

        Only correct for a full-source crawl — called from `run_scrape` (app/scraping/pipeline.py)
        for FULL_SOURCE_REFRESH jobs only, since a filtered SearchQuery would make every listing
        outside that filter look "missing" and get wrongly marked removed.

        Returns the listings just marked removed (not just a count) — the caller uses them to mark
        their market segments dirty (a removal changes that segment's comparable sample).

        Streams instead of `.scalars().all()`-ing every active listing for the source at once — on
        a FULL_SOURCE_REFRESH that's effectively the whole table (tens of thousands of rows for
        this source), which .all() would hold as live ORM objects in the session's identity map
        for as long as the caller keeps the session open (see 2026-09-18 backend memory
        investigation). A listing that's still active gets expunged immediately after the check —
        it's untouched, so there's nothing pending to lose — while a listing this call actually
        marks removed stays attached (the caller reads it right after, and it's a small subset of
        the total).
        """
        result = await self.session.stream_scalars(
            select(Listing).where(Listing.source_id == source_id, Listing.status == ListingStatus.ACTIVE)
        )
        removed = []
        async for listing in result:
            if listing.external_id not in seen_external_ids:
                listing.status = ListingStatus.REMOVED
                removed.append(listing)
            else:
                self.session.expunge(listing)
        return removed

    def _add_snapshot(self, listing: Listing, data: SourceListing, captured_at: datetime) -> None:
        self.session.add(
            ListingSnapshot(
                listing_id=listing.id,
                captured_at=captured_at,
                price=data.price,
                mileage_km=data.mileage_km,
                title=data.title,
                description_hash=_description_hash(data.raw),
                raw_payload=data.raw,
            )
        )


@dataclass
class FollowedListing:
    follow: Follow
    listing: Listing
    # Price the listing had when the user started following it, derived from the append-only
    # snapshot history (the latest snapshot at or before the follow) — not stored on `follows`,
    # so no migration and it also works for follows created before this view existed.
    price_at_follow: int | None


class FollowRepository:
    """Owns Follow persistence — see issue #21. Notification generation on price drop lives in
    app/notifications/matching.py, not here.
    """

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get(self, user_id: uuid.UUID, listing_id: uuid.UUID) -> Follow | None:
        result = await self.session.execute(
            select(Follow).where(Follow.user_id == user_id, Follow.listing_id == listing_id)
        )
        return result.scalar_one_or_none()

    async def follow(self, user_id: uuid.UUID, listing_id: uuid.UUID) -> Follow:
        existing = await self.get(user_id, listing_id)
        if existing is not None:
            return existing
        follow = Follow(user_id=user_id, listing_id=listing_id)
        self.session.add(follow)
        await self.session.flush()
        return follow

    async def unfollow(self, user_id: uuid.UUID, listing_id: uuid.UUID) -> None:
        existing = await self.get(user_id, listing_id)
        if existing is not None:
            await self.session.delete(existing)

    async def list_followers(self, listing_id: uuid.UUID) -> list[Follow]:
        result = await self.session.execute(select(Follow).where(Follow.listing_id == listing_id))
        return list(result.scalars().all())

    async def list_for_user(self, user_id: uuid.UUID, page: int, page_size: int) -> tuple[list[FollowedListing], int]:
        """The user's followed listings, most recently followed first, plus the total count."""
        total = (
            await self.session.execute(select(func.count()).select_from(Follow).where(Follow.user_id == user_id))
        ).scalar_one()
        rows = (
            await self.session.execute(
                select(Follow, Listing)
                .join(Listing, Listing.id == Follow.listing_id)
                .where(Follow.user_id == user_id)
                .order_by(Follow.created_at.desc(), Follow.id)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
        if not rows:
            return [], total

        snapshots = (
            await self.session.execute(
                select(ListingSnapshot.listing_id, ListingSnapshot.captured_at, ListingSnapshot.price)
                .where(ListingSnapshot.listing_id.in_([listing.id for _, listing in rows]))
                .order_by(ListingSnapshot.captured_at.asc())
            )
        ).all()
        history: dict[uuid.UUID, list[tuple[datetime, int]]] = {}
        for listing_id, captured_at, price in snapshots:
            history.setdefault(listing_id, []).append((captured_at, price))

        items = []
        for follow, listing in rows:
            price_at_follow = None
            for captured_at, price in history.get(listing.id, []):
                if captured_at > follow.created_at:
                    break
                price_at_follow = price
            items.append(FollowedListing(follow=follow, listing=listing, price_at_follow=price_at_follow))
        return items, total
