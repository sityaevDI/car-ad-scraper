import uuid
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, computed_field

from app.market.schemas import PriceScoreOut
from app.models.listing import ListingStatus


class ListingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source_id: uuid.UUID
    external_id: str
    canonical_url: str
    title: str
    make: str
    model: str
    production_year: int
    mileage_km: int
    price: int
    currency: str
    fuel_type: str | None
    transmission: str | None
    body_type: str | None
    interior_material: str | None
    air_condition: str | None
    drive_type: str | None
    engine_volume_cc: int | None
    power_hp: int | None
    seats: str | None
    location: str | None
    image_url: str | None
    status: ListingStatus
    first_seen_at: datetime
    last_seen_at: datetime
    last_checked_at: datetime
    # When the ad was published on the source (detail page only; null until enriched).
    published_at: datetime | None = None
    # Set by the route for a logged-in caller (app/listings/repository.py::FollowRepository),
    # never derived from the Listing row itself.
    is_following: bool = False
    # Set by the route via app/market/service.py::MarketPriceService — never derived from the
    # Listing row itself. None when no market snapshot exists yet for this listing's segment.
    price_score: PriceScoreOut | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def on_source_since(self) -> datetime:
        """Start of "time visible on source" (issue #34): the ad's own publish date when known,
        else when this app first saw it — which can be much later than the ad really appeared
        (e.g. everything the 2026-12-25 full refresh reached for the first time).
        """
        return self.published_at or self.first_seen_at

    @computed_field  # type: ignore[prop-decorator]
    @property
    def days_on_source(self) -> int:
        """Whole days the ad has been visible on the source, up to the last crawl that saw it —
        "time visible on source", not time to sale: a removed ad may have been sold, withdrawn or
        relisted under a new id.
        """
        start = _as_utc(self.on_source_since)
        end = _as_utc(self.last_seen_at)
        return max(0, (end - start).days)


def _as_utc(value: datetime) -> datetime:
    # SQLite (tests) hands back naive datetimes for timezone-aware columns.
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


class ListingSnapshotOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    captured_at: datetime
    price: int
    mileage_km: int
    title: str


class ListingHistoryOut(BaseModel):
    listing: ListingOut
    snapshots: list[ListingSnapshotOut]


class FollowedListingOut(BaseModel):
    listing: ListingOut
    followed_at: datetime
    # None when the listing has no snapshot at or before the follow (shouldn't happen for listings
    # scraped by this app — the first snapshot is written with the listing itself).
    price_at_follow: int | None


class FollowedListingsOut(BaseModel):
    items: list[FollowedListingOut]
    total: int
    page: int
    page_size: int
