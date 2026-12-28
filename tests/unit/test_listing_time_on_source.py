"""Issue #34: "time visible on source" on ListingOut, and the publish date it starts from."""

import uuid
from datetime import datetime, timedelta, timezone

from app.listings.schemas import ListingOut
from app.models.listing import ListingStatus
from app.scraping.detail_only_fields import DETAIL_ONLY_FIELDS
from app.sources.polovniautomobili.mapper import parse_published_at


def _listing_out(**overrides) -> ListingOut:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    fields = dict(
        id=uuid.uuid4(),
        source_id=uuid.uuid4(),
        external_id="1",
        canonical_url="https://x.rs/1",
        title="Skoda Octavia",
        make="Skoda",
        model="Octavia",
        production_year=2019,
        mileage_km=100_000,
        price=10_000,
        currency="EUR",
        fuel_type=None,
        transmission=None,
        body_type=None,
        interior_material=None,
        air_condition=None,
        drive_type=None,
        engine_volume_cc=None,
        power_hp=None,
        seats=None,
        location=None,
        image_url=None,
        status=ListingStatus.ACTIVE,
        first_seen_at=now - timedelta(days=3),
        last_seen_at=now,
        last_checked_at=now,
    )
    fields.update(overrides)
    return ListingOut(**fields)


def test_days_on_source_starts_from_publish_date_when_known():
    out = _listing_out(published_at=datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))
    assert out.days_on_source == 30
    assert out.on_source_since == datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def test_days_on_source_falls_back_to_first_seen():
    out = _listing_out(published_at=None)
    assert out.days_on_source == 3
    assert out.on_source_since == out.first_seen_at


def test_days_on_source_ends_at_last_seen_for_a_removed_listing():
    last_seen = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    out = _listing_out(
        status=ListingStatus.REMOVED,
        published_at=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc),
        last_seen_at=last_seen,
    )
    assert out.days_on_source == 9


def test_days_on_source_handles_naive_datetimes_and_never_goes_negative():
    out = _listing_out(
        published_at=datetime(2026, 12, 29, 0, 0),  # naive, after last_seen
        last_seen_at=datetime(2026, 12, 28, 12, 0),
    )
    assert out.days_on_source == 0


def test_days_on_source_is_in_the_api_payload():
    payload = _listing_out().model_dump(mode="json")
    assert payload["days_on_source"] == 3
    assert "on_source_since" in payload


def test_parse_published_at_reads_site_local_time_as_belgrade():
    # 23:00 in Belgrade in August is 21:00 UTC (CEST, UTC+2).
    assert parse_published_at("2026-08-23 23:00:19") == datetime(2026, 8, 23, 21, 0, 19, tzinfo=timezone.utc)
    # In December Belgrade is UTC+1.
    assert parse_published_at("2026-12-01 10:00:00") == datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)


def test_parse_published_at_ignores_missing_or_odd_values():
    assert parse_published_at(None) is None
    assert parse_published_at("") is None
    assert parse_published_at("23.08.2026") is None


def test_published_at_is_a_detail_only_field():
    # So both _enrich_with_detail (new listings) and `python -m app.scraping.backfill` fill it.
    assert "published_at" in DETAIL_ONLY_FIELDS
