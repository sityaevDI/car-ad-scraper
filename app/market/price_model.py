"""Per make/model price curve — the fallback market estimate when a listing's exact segment
(app/market/segment.py) holds fewer than `min_sample_size` comparables, which in practice is most
listings: segments split on nine fields, so ~80% of active cars sit in a segment of one.

The curve, fitted per (source, make, model) on active plus recently removed listings:

    log(price) = intercept + b_age * age + b_km * log1p(mileage_km / 1000)
                 + fuel/transmission offsets (one per level with enough data)

Weighted least squares (removed listings carry `removed_comparable_weight`), refitted once after
dropping residual outliers beyond 3 robust standard deviations. The estimate's low/high range is
the curve's prediction shifted by the 25th/75th percentile of the fitted residuals, the same
interquartile spirit as a segment's price_low/price_high. No estimate outside the year and
mileage range the curve was fitted on, and none for a fuel/transmission level it never saw.

Pure functions, no I/O and no numpy — a handful of coefficients per model is a tiny normal-
equations solve. The caller (service.py) loads rows and persists `PriceModelParams.to_json()`.
"""

import math
from collections import Counter
from dataclasses import asdict, dataclass

from app.market.stats import weighted_quantile
from app.models.market import MarketConfidence

MODEL_ALGORITHM_VERSION = "model-v1"

# A fuel/transmission level needs this many points to get its own offset; rarer levels are folded
# into the baseline (most common) level and estimated with one confidence tier less.
_MIN_LEVEL_POINTS = 10
# Fewer distinct production years than this and the age slope is meaningless.
_MIN_DISTINCT_YEARS = 3
_OUTLIER_ROBUST_SIGMAS = 3.0
# Points left after outlier removal. Higher than a segment's tiers: a curve spans many
# year/mileage combinations, so it needs more data for the same trust per estimate.
_MEDIUM_MIN_POINTS = 60
_HIGH_MIN_POINTS = 150

_DOWNGRADE = {
    MarketConfidence.HIGH: MarketConfidence.MEDIUM,
    MarketConfidence.MEDIUM: MarketConfidence.LOW,
    MarketConfidence.LOW: MarketConfidence.LOW,
}

# None (field not parsed) is a level of its own, like in segment.py.
_NONE_LEVEL = "__none__"


@dataclass(frozen=True)
class ModelPoint:
    production_year: int
    mileage_km: int
    price: int
    fuel_type: str | None
    transmission: str | None
    weight: float


@dataclass
class PriceModelParams:
    reference_year: int
    intercept: float
    age_coef: float
    log_km_coef: float
    # level -> offset; the baseline level is present with 0.0. Rare levels are in *_pooled and
    # priced as the baseline.
    fuel_baseline: str
    transmission_baseline: str
    fuel_offsets: dict[str, float]
    transmission_offsets: dict[str, float]
    fuel_pooled: list[str]
    transmission_pooled: list[str]
    residual_q25: float
    residual_q75: float
    year_min: int
    year_max: int
    mileage_min: int
    mileage_max: int
    fitted_points: int

    def to_json(self) -> dict:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict) -> "PriceModelParams":
        return cls(**data)


@dataclass
class ModelEstimate:
    estimated_price: int
    price_low: int
    price_high: int
    confidence: MarketConfidence


def _level(value: str | None) -> str:
    return _NONE_LEVEL if value is None else value


def _log_km(mileage_km: int) -> float:
    return math.log1p(max(mileage_km, 0) / 1000)


def _levels(points: list[ModelPoint], attr: str) -> tuple[str, list[str], list[str]]:
    """(baseline, levels with their own offset, pooled rare levels)."""
    counts = Counter(_level(getattr(point, attr)) for point in points)
    baseline = counts.most_common(1)[0][0]
    own = sorted(level for level, n in counts.items() if level != baseline and n >= _MIN_LEVEL_POINTS)
    pooled = sorted(level for level, n in counts.items() if level != baseline and n < _MIN_LEVEL_POINTS)
    return baseline, own, pooled


def _row(point: ModelPoint, reference_year: int, fuel_own: list[str], trans_own: list[str]) -> list[float]:
    fuel = _level(point.fuel_type)
    trans = _level(point.transmission)
    return (
        [1.0, float(reference_year - point.production_year), _log_km(point.mileage_km)]
        + [1.0 if fuel == level else 0.0 for level in fuel_own]
        + [1.0 if trans == level else 0.0 for level in trans_own]
    )


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting; None when (near-)singular."""
    size = len(vector)
    a = [row[:] + [vector[i]] for i, row in enumerate(matrix)]
    for col in range(size):
        pivot = max(range(col, size), key=lambda r: abs(a[r][col]))
        if abs(a[pivot][col]) < 1e-9:
            return None
        a[col], a[pivot] = a[pivot], a[col]
        for r in range(col + 1, size):
            factor = a[r][col] / a[col][col]
            for c in range(col, size + 1):
                a[r][c] -= factor * a[col][c]
    result = [0.0] * size
    for r in range(size - 1, -1, -1):
        result[r] = (a[r][size] - sum(a[r][c] * result[c] for c in range(r + 1, size))) / a[r][r]
    return result


def _wls(rows: list[list[float]], targets: list[float], weights: list[float]) -> list[float] | None:
    width = len(rows[0])
    xtx = [[0.0] * width for _ in range(width)]
    xty = [0.0] * width
    for row, target, weight in zip(rows, targets, weights):
        for i in range(width):
            wi = weight * row[i]
            xty[i] += wi * target
            for j in range(width):
                xtx[i][j] += wi * row[j]
    return _solve(xtx, xty)


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _fit_once(points: list[ModelPoint], reference_year: int) -> tuple[list[float], list[float], tuple] | None:
    """Returns (coefficients, residuals, (fuel levels, transmission levels)) or None."""
    fuel_base, fuel_own, fuel_pooled = _levels(points, "fuel_type")
    trans_base, trans_own, trans_pooled = _levels(points, "transmission")
    rows = [_row(p, reference_year, fuel_own, trans_own) for p in points]
    targets = [math.log(p.price) for p in points]
    coefficients = _wls(rows, targets, [p.weight for p in points])
    if coefficients is None:
        return None
    residuals = [t - sum(c * x for c, x in zip(coefficients, row)) for row, t in zip(rows, targets)]
    levels = (fuel_base, fuel_own, fuel_pooled, trans_base, trans_own, trans_pooled)
    return coefficients, residuals, levels


def fit_price_model(points: list[ModelPoint], *, reference_year: int, min_sample_size: int) -> PriceModelParams | None:
    """None when there's too little data, too few distinct years, or the fit is singular."""
    points = [p for p in points if p.price > 0 and p.weight > 0]
    if len(points) < min_sample_size or len({p.production_year for p in points}) < _MIN_DISTINCT_YEARS:
        return None

    first = _fit_once(points, reference_year)
    if first is None:
        return None
    _, residuals, _ = first
    center = _median(residuals)
    robust_sigma = 1.4826 * _median([abs(r - center) for r in residuals])
    if robust_sigma > 0:
        kept = [p for p, r in zip(points, residuals) if abs(r - center) <= _OUTLIER_ROBUST_SIGMAS * robust_sigma]
    else:
        kept = points
    if len(kept) < min_sample_size or len({p.production_year for p in kept}) < _MIN_DISTINCT_YEARS:
        return None

    second = _fit_once(kept, reference_year)
    if second is None:
        return None
    coefficients, residuals, levels = second
    fuel_base, fuel_own, fuel_pooled, trans_base, trans_own, trans_pooled = levels

    ordered_residuals = sorted(zip(residuals, (p.weight for p in kept)))
    fuel_offsets = {fuel_base: 0.0, **{level: coefficients[3 + i] for i, level in enumerate(fuel_own)}}
    trans_start = 3 + len(fuel_own)
    trans_offsets = {trans_base: 0.0, **{level: coefficients[trans_start + i] for i, level in enumerate(trans_own)}}
    return PriceModelParams(
        reference_year=reference_year,
        intercept=coefficients[0],
        age_coef=coefficients[1],
        log_km_coef=coefficients[2],
        fuel_baseline=fuel_base,
        transmission_baseline=trans_base,
        fuel_offsets=fuel_offsets,
        transmission_offsets=trans_offsets,
        fuel_pooled=fuel_pooled,
        transmission_pooled=trans_pooled,
        residual_q25=weighted_quantile(ordered_residuals, 0.25),
        residual_q75=weighted_quantile(ordered_residuals, 0.75),
        year_min=min(p.production_year for p in kept),
        year_max=max(p.production_year for p in kept),
        mileage_min=min(p.mileage_km for p in kept),
        mileage_max=max(p.mileage_km for p in kept),
        fitted_points=len(kept),
    )


def _offset(level: str, offsets: dict[str, float], pooled: list[str], baseline: str) -> tuple[float, bool] | None:
    """(offset, is_pooled) or None for a level the curve never saw."""
    if level in offsets:
        return offsets[level], False
    if level in pooled:
        return offsets[baseline], True
    return None


def estimate_with_model(
    params: PriceModelParams,
    *,
    production_year: int,
    mileage_km: int,
    fuel_type: str | None,
    transmission: str | None,
    high_dispersion_ratio: float,
) -> ModelEstimate | None:
    if not (params.year_min <= production_year <= params.year_max):
        return None
    if not (params.mileage_min <= mileage_km <= params.mileage_max):
        return None
    fuel = _offset(_level(fuel_type), params.fuel_offsets, params.fuel_pooled, params.fuel_baseline)
    trans = _offset(
        _level(transmission), params.transmission_offsets, params.transmission_pooled, params.transmission_baseline
    )
    if fuel is None or trans is None:
        return None

    log_price = (
        params.intercept
        + params.age_coef * (params.reference_year - production_year)
        + params.log_km_coef * _log_km(mileage_km)
        + fuel[0]
        + trans[0]
    )
    estimated = math.exp(log_price)
    low = math.exp(log_price + params.residual_q25)
    high = math.exp(log_price + params.residual_q75)

    if params.fitted_points >= _HIGH_MIN_POINTS:
        confidence = MarketConfidence.HIGH
    elif params.fitted_points >= _MEDIUM_MIN_POINTS:
        confidence = MarketConfidence.MEDIUM
    else:
        confidence = MarketConfidence.LOW
    if (high - low) / estimated > high_dispersion_ratio:
        confidence = _DOWNGRADE[confidence]
    if fuel[1] or trans[1]:
        confidence = _DOWNGRADE[confidence]

    return ModelEstimate(
        estimated_price=round(estimated), price_low=round(low), price_high=round(high), confidence=confidence
    )
