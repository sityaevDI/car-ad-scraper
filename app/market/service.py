"""Orchestrates market price computation and lookup. Computation (recompute_segment/recompute_due)
runs from the batch cron job (app/scraping/scheduler.py::recompute_dirty_market_segments); lookups
(get_market_comparison/get_price_score(s)) run on API read paths and never compute synchronously —
see app/market/__init__.py for the overall flow.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.market.confidence import ALGORITHM_VERSION, score_confidence
from app.market.config import get_market_config
from app.market.price_model import (
    MODEL_ALGORITHM_VERSION,
    ModelPoint,
    PriceModelParams,
    estimate_with_model,
    fit_price_model,
)
from app.market.pricing import score_listing
from app.market.repository import MarketRepository
from app.market.schemas import MarketComparisonOut, MarketEstimateOut, PriceScoreOut
from app.market.segment import SegmentCriteria, segment_criteria_for_listing, segment_criteria_from_row
from app.market.stats import robust_estimate
from app.models.listing import Listing, ListingStatus
from app.models.market import MarketConfidence, MarketConfig, MarketPriceModel, MarketPriceSnapshot


@dataclass
class ResolvedEstimate:
    """What a listing is compared against: its segment snapshot when the segment has enough
    comparables, else its make/model price curve (app/market/price_model.py), else the
    INSUFFICIENT snapshot as before.
    """

    estimated_price: int | None
    currency: str
    price_low: int | None
    price_high: int | None
    confidence: MarketConfidence
    comparable_listings_count: int
    computed_at: datetime
    algorithm_version: str

    @classmethod
    def from_snapshot(cls, snapshot: MarketPriceSnapshot) -> "ResolvedEstimate":
        return cls(
            estimated_price=snapshot.estimated_price,
            currency=snapshot.currency,
            price_low=snapshot.price_low,
            price_high=snapshot.price_high,
            confidence=snapshot.confidence,
            comparable_listings_count=snapshot.sample_size,
            computed_at=snapshot.computed_at,
            algorithm_version=snapshot.algorithm_version,
        )


def _removed_since(config: MarketConfig, now: datetime) -> datetime | None:
    if config.removed_comparables_days <= 0 or config.removed_comparable_weight <= 0:
        return None
    return now - timedelta(days=config.removed_comparables_days)


def resolve_estimate(
    listing: Listing,
    snapshot: MarketPriceSnapshot | None,
    model: MarketPriceModel | None,
    config: MarketConfig,
) -> ResolvedEstimate | None:
    if snapshot is not None and snapshot.confidence != MarketConfidence.INSUFFICIENT:
        return ResolvedEstimate.from_snapshot(snapshot)
    if model is not None:
        estimate = estimate_with_model(
            PriceModelParams.from_json(model.params),
            production_year=listing.production_year,
            mileage_km=listing.mileage_km,
            fuel_type=listing.fuel_type,
            transmission=listing.transmission,
            high_dispersion_ratio=config.confidence_high_dispersion_ratio,
        )
        if estimate is not None:
            return ResolvedEstimate(
                estimated_price=estimate.estimated_price,
                currency=listing.currency,
                price_low=estimate.price_low,
                price_high=estimate.price_high,
                confidence=estimate.confidence,
                comparable_listings_count=model.sample_size,
                computed_at=model.computed_at,
                algorithm_version=model.algorithm_version,
            )
    if snapshot is not None:
        return ResolvedEstimate.from_snapshot(snapshot)
    return None


class MarketPriceService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repository = MarketRepository(session)

    async def recompute_segment(self, criteria: SegmentCriteria, config: MarketConfig) -> MarketPriceSnapshot:
        now = datetime.now(timezone.utc)
        active, removed = await self.repository.get_comparables_for_segment(
            criteria, mileage_bucket_km=config.mileage_bucket_km, removed_since=_removed_since(config, now)
        )
        # Removed listings are recent sales (or withdrawals) at their last asking price — weaker
        # evidence than a live price, hence the lower weight. sample_size still counts them as one
        # each, so min_sample_size means "this many cars", not "this much weight".
        prices = [listing.price for listing in active] + [listing.price for listing in removed]
        weights = [1.0] * len(active) + [config.removed_comparable_weight] * len(removed)
        estimate = robust_estimate(
            prices,
            iqr_multiplier=config.outlier_iqr_multiplier,
            min_sample_size=config.min_sample_size,
            weights=weights,
        )
        confidence = score_confidence(
            estimate,
            confidence_medium_min_sample=config.confidence_medium_min_sample,
            confidence_high_min_sample=config.confidence_high_min_sample,
            high_dispersion_ratio=config.confidence_high_dispersion_ratio,
        )
        snapshot = MarketPriceSnapshot(
            segment_key=criteria.key(),
            **criteria.as_columns(),
            computed_at=now,
            algorithm_version=ALGORITHM_VERSION,
            sample_size=estimate.sample_size,
            filtered_sample_size=estimate.filtered_sample_size,
            estimated_price=estimate.estimated_price,
            price_low=estimate.price_low,
            price_high=estimate.price_high,
            confidence=confidence,
        )
        await self.repository.write_snapshot(snapshot)
        return snapshot

    async def recompute_due(self, batch_size: int) -> int:
        """Called from the cron job — one commit per batch, not per segment, so a mid-batch
        failure doesn't leave earlier segments in this batch half-written (arq retries the whole
        job on an unhandled exception, and a partial commit would make that retry redo work that
        already landed).
        """
        config = await get_market_config(self.session)
        dirty = await self.repository.pop_due_dirty(batch_size)
        for row in dirty:
            await self.recompute_segment(segment_criteria_from_row(row), config)
        return len(dirty)

    async def fit_price_models(self) -> int:
        """Daily refit of every (source, make, model) price curve — see app/market/price_model.py.
        Replaces the whole market_price_models table in one commit; returns how many curves were
        fitted. make/model are grouped by Python `.lower()`, same as segment keys.
        """
        config = await get_market_config(self.session)
        now = datetime.now(timezone.utc)
        rows = await self.repository.get_price_model_rows(removed_since=_removed_since(config, now))

        groups: dict[tuple[uuid.UUID, str, str], list[ModelPoint]] = defaultdict(list)
        for row in rows:
            weight = 1.0 if row.status == ListingStatus.ACTIVE else config.removed_comparable_weight
            groups[(row.source_id, row.make.lower(), row.model.lower())].append(
                ModelPoint(
                    production_year=row.production_year,
                    mileage_km=row.mileage_km,
                    price=row.price,
                    fuel_type=row.fuel_type,
                    transmission=row.transmission,
                    weight=weight,
                )
            )

        models: list[MarketPriceModel] = []
        for (source_id, make, model), points in groups.items():
            params = fit_price_model(points, reference_year=now.year, min_sample_size=config.model_min_sample_size)
            if params is None:
                continue
            models.append(
                MarketPriceModel(
                    source_id=source_id,
                    make=make,
                    model=model,
                    computed_at=now,
                    algorithm_version=MODEL_ALGORITHM_VERSION,
                    sample_size=len(points),
                    fitted_sample_size=params.fitted_points,
                    params=params.to_json(),
                )
            )

        await self.repository.replace_price_models(models)
        await self.session.commit()
        return len(models)

    async def get_market_comparison(self, listing: Listing) -> MarketComparisonOut:
        config = await get_market_config(self.session)
        criteria = segment_criteria_for_listing(listing, mileage_bucket_km=config.mileage_bucket_km)
        snapshot = await self.repository.get_latest_snapshot(criteria.key())
        models = await self.repository.get_price_models([listing])
        model = models.get((listing.source_id, listing.make.lower(), listing.model.lower()))
        resolved = resolve_estimate(listing, snapshot, model, config)
        if resolved is None:
            return MarketComparisonOut(market=None, price_score=None)

        market = MarketEstimateOut(
            estimated_price=resolved.estimated_price,
            currency=resolved.currency,
            price_low=resolved.price_low,
            price_high=resolved.price_high,
            confidence=resolved.confidence,
            comparable_listings_count=resolved.comparable_listings_count,
            computed_at=resolved.computed_at,
            algorithm_version=resolved.algorithm_version,
        )

        price_score_out = None
        if resolved.confidence != MarketConfidence.INSUFFICIENT:
            weights = await self.repository.get_equipment_weights()
            score = score_listing(
                listing.price,
                listing.equipment,
                resolved,
                weights,
                max_equipment_adjustment_pct=config.max_equipment_adjustment_pct,
                deviation_market_band_pct=config.deviation_market_band_pct,
                deviation_significant_band_pct=config.deviation_significant_band_pct,
            )
            price_score_out = PriceScoreOut(
                price_ratio=score.price_ratio, deviation_pct=score.deviation_pct, label=score.label
            )

        return MarketComparisonOut(market=market, price_score=price_score_out)

    async def get_price_score(self, listing: Listing) -> PriceScoreOut | None:
        scores = await self.get_price_scores([listing])
        return scores.get(listing.id)

    async def get_price_scores(self, listings: list[Listing]) -> dict[uuid.UUID, PriceScoreOut]:
        """Batched — one snapshot query and one price-model query for the whole page instead of
        N+1. Used by
        app/search/service.py's flat (ungrouped) results and app/api/v1/listings.py's
        `_to_listing_out`.
        """
        if not listings:
            return {}
        config = await get_market_config(self.session)
        segment_key_by_listing_id = {
            listing.id: segment_criteria_for_listing(listing, mileage_bucket_km=config.mileage_bucket_km).key()
            for listing in listings
        }
        snapshots = await self.repository.get_latest_snapshots(list(set(segment_key_by_listing_id.values())))
        models = await self.repository.get_price_models(listings)
        weights = await self.repository.get_equipment_weights()

        result: dict[uuid.UUID, PriceScoreOut] = {}
        for listing in listings:
            resolved = resolve_estimate(
                listing,
                snapshots.get(segment_key_by_listing_id[listing.id]),
                models.get((listing.source_id, listing.make.lower(), listing.model.lower())),
                config,
            )
            if resolved is None or resolved.confidence == MarketConfidence.INSUFFICIENT:
                continue
            score = score_listing(
                listing.price,
                listing.equipment,
                resolved,
                weights,
                max_equipment_adjustment_pct=config.max_equipment_adjustment_pct,
                deviation_market_band_pct=config.deviation_market_band_pct,
                deviation_significant_band_pct=config.deviation_significant_band_pct,
            )
            result[listing.id] = PriceScoreOut(
                price_ratio=score.price_ratio, deviation_pct=score.deviation_pct, label=score.label
            )
        return result
