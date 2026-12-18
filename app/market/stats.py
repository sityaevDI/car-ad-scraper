"""Robust price statistics for one comparable-listing segment — docs/adr/06_SEARCH_MARKET.md §5/§8.
Pure functions, no I/O — the caller (service.py) supplies the raw price list.
"""

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass
class RawEstimate:
    sample_size: int
    filtered_sample_size: int
    estimated_price: int | None
    price_low: int | None
    price_high: int | None


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolation quantile (same method as numpy's default `linear` interpolation) — no
    numpy dependency for what's a handful of values per segment. `sorted_values` must be sorted
    and non-empty.
    """
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    lower = int(pos)
    upper = min(lower + 1, len(sorted_values) - 1)
    fraction = pos - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction


def weighted_quantile(pairs: Sequence[tuple[float, float]], q: float) -> float:
    """Quantile of (value, weight) pairs, `pairs` sorted by value and non-empty, all weights > 0.
    Equal weights use `_quantile` itself, so an all-active sample gives exactly the numbers it
    gave before weights existed. Unequal weights place each value at the midpoint of its
    cumulative weight and interpolate linearly between neighbours.
    """
    weights = [w for _, w in pairs]
    if min(weights) == max(weights):
        return _quantile([v for v, _ in pairs], q)
    total = sum(weights)
    positions = []
    cumulative = 0.0
    for _, w in pairs:
        positions.append((cumulative + w / 2) / total)
        cumulative += w
    if q <= positions[0]:
        return float(pairs[0][0])
    if q >= positions[-1]:
        return float(pairs[-1][0])
    for i in range(1, len(pairs)):
        if q <= positions[i]:
            left, right = positions[i - 1], positions[i]
            fraction = (q - left) / (right - left)
            return pairs[i - 1][0] + (pairs[i][0] - pairs[i - 1][0]) * fraction
    return float(pairs[-1][0])  # unreachable: q < positions[-1] was handled above


def robust_estimate(
    prices: list[int],
    *,
    iqr_multiplier: float,
    min_sample_size: int,
    weights: list[float] | None = None,
) -> RawEstimate:
    """IQR-filtered (weighted) median + interquartile price range. Below `min_sample_size` raw
    listings, returns an estimate with null price fields — confidence.py turns that into
    INSUFFICIENT rather than showing a number nobody should trust.

    `weights` (one per price, default all 1.0) lets recently removed comparables count for less
    than active ones — see app/market/service.py. Sample sizes stay raw counts either way.
    """
    sample_size = len(prices)
    if sample_size == 0 or sample_size < min_sample_size:
        return RawEstimate(sample_size, filtered_sample_size=0, estimated_price=None, price_low=None, price_high=None)

    if weights is None:
        weights = [1.0] * sample_size
    ordered = sorted(zip(prices, weights))
    q1 = weighted_quantile(ordered, 0.25)
    q3 = weighted_quantile(ordered, 0.75)
    iqr = q3 - q1
    low_fence = q1 - iqr_multiplier * iqr
    high_fence = q3 + iqr_multiplier * iqr
    # A degenerate fence (e.g. every price identical, iqr=0) would exclude everything outside that
    # single value — fall back to the unfiltered set rather than reporting zero comparables.
    filtered = [pair for pair in ordered if low_fence <= pair[0] <= high_fence] or ordered

    median = weighted_quantile(filtered, 0.5)
    price_low = weighted_quantile(filtered, 0.25)
    price_high = weighted_quantile(filtered, 0.75)

    return RawEstimate(
        sample_size=sample_size,
        filtered_sample_size=len(filtered),
        estimated_price=round(median),
        price_low=round(price_low),
        price_high=round(price_high),
    )
