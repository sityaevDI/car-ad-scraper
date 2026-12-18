import pytest

from app.market.stats import robust_estimate


def test_empty_prices_returns_insufficient():
    estimate = robust_estimate([], iqr_multiplier=1.5, min_sample_size=5)

    assert estimate.sample_size == 0
    assert estimate.filtered_sample_size == 0
    assert estimate.estimated_price is None
    assert estimate.price_low is None
    assert estimate.price_high is None


def test_below_min_sample_size_returns_insufficient():
    estimate = robust_estimate([10_000, 11_000, 12_000], iqr_multiplier=1.5, min_sample_size=5)

    assert estimate.sample_size == 3
    assert estimate.estimated_price is None


def test_all_identical_prices():
    estimate = robust_estimate([10_000] * 6, iqr_multiplier=1.5, min_sample_size=5)

    assert estimate.filtered_sample_size == 6
    assert estimate.estimated_price == 10_000
    assert estimate.price_low == 10_000
    assert estimate.price_high == 10_000


def test_single_outlier_is_excluded_from_the_median():
    prices = [10_000, 10_200, 10_400, 10_600, 10_800, 50_000]

    estimate = robust_estimate(prices, iqr_multiplier=1.5, min_sample_size=5)

    assert estimate.sample_size == 6
    assert estimate.filtered_sample_size == 5
    assert estimate.estimated_price == 10_400
    assert estimate.price_high < 50_000


def test_at_min_sample_size_boundary_is_included():
    estimate = robust_estimate([10_000, 11_000, 12_000, 13_000, 14_000], iqr_multiplier=1.5, min_sample_size=5)

    assert estimate.estimated_price is not None


def test_weighted_quantile_with_equal_weights_matches_unweighted():
    from app.market.stats import _quantile, weighted_quantile

    values = [10_000, 11_000, 12_500, 13_000, 20_000]
    for q in (0.25, 0.5, 0.75):
        assert weighted_quantile([(v, 1.0) for v in values], q) == pytest.approx(_quantile(values, q))


def test_weighted_quantile_leans_toward_heavier_points():
    from app.market.stats import weighted_quantile

    light_high = [(10_000, 1.0), (10_000, 1.0), (20_000, 0.25), (20_000, 0.25)]
    assert weighted_quantile(light_high, 0.5) < 15_000


def test_robust_estimate_with_down_weighted_points_moves_the_median_less():
    prices = [10_000, 10_000, 10_000, 12_000, 12_000, 12_000]
    unweighted = robust_estimate(prices, iqr_multiplier=1.5, min_sample_size=5)
    weighted = robust_estimate(prices, iqr_multiplier=1.5, min_sample_size=5, weights=[1.0, 1.0, 1.0, 0.5, 0.5, 0.5])

    assert unweighted.estimated_price == 11_000
    assert weighted.estimated_price is not None
    assert weighted.estimated_price < unweighted.estimated_price
    # Sample sizes stay raw counts — weight changes trust in a point, not how many cars there are.
    assert weighted.sample_size == 6
    assert weighted.filtered_sample_size == 6
