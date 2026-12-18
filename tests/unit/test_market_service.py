from sqlalchemy import select

from app.market.config import get_market_config
from app.market.segment import segment_criteria_for_listing
from app.market.service import MarketPriceService
from app.models.market import MarketConfidence, MarketDirtySegment
from tests.conftest import make_listing, seed_source


async def test_recompute_due_processes_dirty_segments_and_clears_the_queue(session):
    source = await seed_source(session)
    listings = [
        make_listing(source.id, price=10_000, mileage_km=40_000),
        make_listing(source.id, price=10_400, mileage_km=42_000),
        make_listing(source.id, price=10_800, mileage_km=45_000),
        make_listing(source.id, price=10_200, mileage_km=48_000),
        make_listing(source.id, price=9_800, mileage_km=50_000),
    ]
    for listing in listings:
        session.add(listing)
    await session.commit()

    service = MarketPriceService(session)
    config = await get_market_config(session)
    criteria = segment_criteria_for_listing(listings[0], mileage_bucket_km=config.mileage_bucket_km)
    await service.repository.mark_dirty(criteria)
    await session.commit()

    processed = await service.recompute_due(batch_size=200)
    await session.commit()

    assert processed == 1
    remaining_dirty = (await session.execute(select(MarketDirtySegment))).scalars().all()
    assert remaining_dirty == []

    snapshot = await service.repository.get_latest_snapshot(criteria.key())
    assert snapshot is not None
    assert snapshot.sample_size == 5
    assert snapshot.confidence in (MarketConfidence.LOW, MarketConfidence.MEDIUM, MarketConfidence.HIGH)
    assert snapshot.estimated_price is not None


async def test_recompute_segment_below_min_sample_size_is_insufficient(session):
    source = await seed_source(session)
    listing_a = make_listing(source.id, price=10_000, external_id="a")
    listing_b = make_listing(source.id, price=10_500, external_id="b")
    session.add(listing_a)
    session.add(listing_b)
    await session.commit()

    service = MarketPriceService(session)
    config = await get_market_config(session)  # default market_min_sample_size is 5
    criteria = segment_criteria_for_listing(listing_a, mileage_bucket_km=config.mileage_bucket_km)

    snapshot = await service.recompute_segment(criteria, config)
    await session.commit()

    assert snapshot.confidence == MarketConfidence.INSUFFICIENT
    assert snapshot.estimated_price is None
    assert snapshot.sample_size == 2


async def test_get_market_comparison_returns_none_when_no_snapshot_exists_yet(session):
    source = await seed_source(session)
    listing = make_listing(source.id, price=10_000)
    session.add(listing)
    await session.commit()

    result = await MarketPriceService(session).get_market_comparison(listing)

    assert result.market is None
    assert result.price_score is None


async def test_get_market_comparison_after_recompute(session):
    source = await seed_source(session)
    listings = [make_listing(source.id, price=10_000 + i * 100, external_id=str(i)) for i in range(6)]
    for listing in listings:
        session.add(listing)
    await session.commit()

    service = MarketPriceService(session)
    config = await get_market_config(session)
    criteria = segment_criteria_for_listing(listings[0], mileage_bucket_km=config.mileage_bucket_km)
    await service.recompute_segment(criteria, config)
    await session.commit()

    result = await service.get_market_comparison(listings[0])

    assert result.market is not None
    assert result.market.comparable_listings_count == 6
    assert result.market.confidence != MarketConfidence.INSUFFICIENT
    assert result.price_score is not None


async def test_get_price_scores_is_batched_across_listings(session):
    source = await seed_source(session)
    listings = [make_listing(source.id, price=10_000 + i * 50, external_id=str(i)) for i in range(6)]
    for listing in listings:
        session.add(listing)
    await session.commit()

    service = MarketPriceService(session)
    config = await get_market_config(session)
    criteria = segment_criteria_for_listing(listings[0], mileage_bucket_km=config.mileage_bucket_km)
    await service.recompute_segment(criteria, config)
    await session.commit()

    scores = await service.get_price_scores(listings)

    assert len(scores) == 6
    for listing in listings:
        assert listing.id in scores


async def test_recompute_segment_counts_recently_removed_listings_but_not_old_ones(session):
    from datetime import datetime, timedelta, timezone

    from app.models.listing import ListingStatus

    source = await seed_source(session)
    now = datetime.now(timezone.utc)
    active = [make_listing(source.id, price=10_000 + i * 100, external_id=f"a{i}") for i in range(3)]
    recent = [
        make_listing(
            source.id,
            price=10_100 + i * 100,
            external_id=f"r{i}",
            status=ListingStatus.REMOVED,
            last_seen_at=now - timedelta(days=10),
        )
        for i in range(2)
    ]
    old = make_listing(
        source.id, price=10_000, external_id="old", status=ListingStatus.REMOVED, last_seen_at=now - timedelta(days=200)
    )
    session.add_all([*active, *recent, old])
    await session.commit()

    service = MarketPriceService(session)
    config = await get_market_config(session)  # default: removed within 90 days count, weight 0.5
    criteria = segment_criteria_for_listing(active[0], mileage_bucket_km=config.mileage_bucket_km)

    snapshot = await service.recompute_segment(criteria, config)
    await session.commit()

    # 3 active + 2 recent removed reach min_sample_size 5; the 200-day-old one is left out.
    assert snapshot.sample_size == 5
    assert snapshot.confidence != MarketConfidence.INSUFFICIENT

    config.removed_comparables_days = 0
    snapshot = await service.recompute_segment(criteria, config)
    assert snapshot.sample_size == 3
    assert snapshot.confidence == MarketConfidence.INSUFFICIENT


def _curve_listings(source_id, n: int):
    """n Octavias spread over years and mileage so no exact segment reaches min_sample_size,
    priced on a simple depreciation curve."""
    import math

    listings = []
    for i in range(n):
        year = 2015 + i % 7
        mileage = 60_000 + (i * 37_000) % 200_000
        price = round(25_000 * math.exp(-0.09 * (2026 - year)) * (1 - mileage / 1_000_000) * (1 + (i % 5 - 2) * 0.01))
        listings.append(
            make_listing(source_id, external_id=f"c{i}", production_year=year, mileage_km=mileage, price=price)
        )
    return listings


async def test_fit_price_models_gives_an_estimate_where_the_segment_is_too_small(session):
    source = await seed_source(session)
    listings = _curve_listings(source.id, 70)
    session.add_all(listings)
    await session.commit()

    service = MarketPriceService(session)
    fitted = await service.fit_price_models()
    assert fitted == 1

    target = listings[0]
    config = await get_market_config(session)
    criteria = segment_criteria_for_listing(target, mileage_bucket_km=config.mileage_bucket_km)
    insufficient = await service.recompute_segment(criteria, config)
    await session.commit()
    assert insufficient.confidence == MarketConfidence.INSUFFICIENT

    comparison = await service.get_market_comparison(target)
    assert comparison.market is not None
    assert comparison.market.algorithm_version == "model-v1"
    assert comparison.market.confidence != MarketConfidence.INSUFFICIENT
    assert comparison.market.comparable_listings_count == 70
    assert abs(comparison.market.estimated_price - target.price) / target.price < 0.1
    assert comparison.price_score is not None

    scores = await service.get_price_scores(listings[:5])
    assert set(scores) == {listing.id for listing in listings[:5]}


async def test_segment_estimate_wins_over_the_price_model(session):
    source = await seed_source(session)
    listings = _curve_listings(source.id, 70)
    segment_mates = [make_listing(source.id, price=50_000, external_id=f"s{i}") for i in range(5)]
    session.add_all([*listings, *segment_mates])
    await session.commit()

    service = MarketPriceService(session)
    await service.fit_price_models()
    config = await get_market_config(session)
    criteria = segment_criteria_for_listing(segment_mates[0], mileage_bucket_km=config.mileage_bucket_km)
    await service.recompute_segment(criteria, config)
    await session.commit()

    comparison = await service.get_market_comparison(segment_mates[0])
    assert comparison.market is not None
    assert comparison.market.algorithm_version == "v1"
    assert comparison.market.estimated_price == 50_000


async def test_fit_price_models_skips_models_with_too_little_data(session):
    source = await seed_source(session)
    session.add_all(_curve_listings(source.id, 10))
    await session.commit()

    assert await MarketPriceService(session).fit_price_models() == 0
