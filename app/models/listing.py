import enum
import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, Enum, ForeignKey, Index, Integer, String, Uuid, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import UniqueConstraint

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPkMixin, utcnow


class ListingStatus(str, enum.Enum):
    ACTIVE = "active"
    REMOVED = "removed"


class Listing(UUIDPkMixin, TimestampMixin, Base):
    """A single listing on a single source. Base unit of the domain — see
    docs/adr/02_DOMAIN_MODEL.md §1. Never deleted merely because it disappeared from the
    source; ListingSnapshot rows carry its history.
    """

    __tablename__ = "listings"
    __table_args__ = (
        UniqueConstraint("source_id", "external_id", name="uq_listings_source_external_id"),
        Index("ix_listings_equipment", "equipment", postgresql_using="gin"),
        # Back MarketRepository.get_comparables_for_segment (market recompute cron, every
        # minute): without them each segment recompute was a full scan of listings. One partial
        # index per status the recompute reads; mileage last since it's the only range condition
        # (last_seen_at on removed rows is checked on the few rows the index returns).
        Index(
            "ix_listings_active_segment",
            "source_id",
            "production_year",
            "fuel_type",
            "transmission",
            "body_type",
            "mileage_km",
            postgresql_where=text("status = 'ACTIVE'"),
        ),
        Index(
            "ix_listings_removed_segment",
            "source_id",
            "production_year",
            "fuel_type",
            "transmission",
            "body_type",
            "mileage_km",
            postgresql_where=text("status = 'REMOVED'"),
        ),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("sources.id"), nullable=False)
    external_id: Mapped[str] = mapped_column(String(64), nullable=False)
    canonical_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False)

    make: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    model: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    generation_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("generations.id"), nullable=True)

    production_year: Mapped[int] = mapped_column(Integer, nullable=False)
    mileage_km: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="EUR", nullable=False)

    fuel_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    transmission: Mapped[str | None] = mapped_column(String(32), nullable=True)
    body_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Backfilled once from the listing detail page, same as `equipment` below — search-page
    # results don't reliably carry it (only sometimes, buried in a premium listing's
    # `featuredInfo.interiorMaterial` display string) — see app/scraping/pipeline.py's
    # `_enrich_with_detail`.
    interior_material: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Same one-time detail-page backfill as `interior_material` above, for the same reason (the
    # search-page results JSON doesn't carry it at all) — see app/scraping/pipeline.py's
    # `_enrich_with_detail`.
    air_condition: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Same one-time detail-page backfill as `air_condition` above — the search-page results JSON
    # doesn't carry `drive` at all (only sometimes, buried in a premium listing's
    # `featuredInfo.drive` display string) — see app/scraping/pipeline.py's `_enrich_with_detail`.
    drive_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # When the ad was published on the source — detail page only, same one-time backfill as
    # drive_type above (app/scraping/detail_only_fields.py). Null for listings not yet enriched;
    # ListingOut.days_on_source falls back to first_seen_at then.
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    engine_volume_cc: Mapped[int | None] = mapped_column(Integer, nullable=True)
    power_hp: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Unlike interior_material/air_condition, the search-results page carries this reliably (every
    # entry has it) — set directly on creation, same as fuel_type/body_type below.
    seats: Mapped[str | None] = mapped_column(String(4), nullable=True)

    location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    seller_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    seller_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # Backfilled once from the listing detail page the first time it's seen (search-page results
    # don't carry it) — see app/scraping/pipeline.py's new-listing enrichment step. Normalized
    # slugs from app/sources/polovniautomobili/mapper.py's equipment vocabulary. Native ARRAY (with
    # a GIN index below) for `@>` containment filtering on Postgres; the sqlite variant is only
    # there so the test suite's in-memory sqlite db (see tests/conftest.py) can create this table —
    # equipment filtering itself is Postgres-only, same as the GIN index.
    equipment: Mapped[list[str]] = mapped_column(
        ARRAY(String).with_variant(JSON(), "sqlite"), default=list, nullable=False
    )

    status: Mapped[ListingStatus] = mapped_column(
        Enum(ListingStatus, native_enum=False, length=16), default=ListingStatus.ACTIVE, nullable=False
    )

    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    last_checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
